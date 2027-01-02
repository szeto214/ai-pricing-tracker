"""Ekstraksi terstruktur — pendekatan hybrid.

Urutan percobaan:
  1. adapter khusus situs (collector/adapters/<slug>.py)  -> paling akurat
  2. JSON-LD schema.org Offer/Product                      -> resmi, jarang patah
  3. heuristik DOM                                         -> jaring pengaman

Prinsip: ekstraksi yang gagal TIDAK boleh menggagalkan pengarsipan. Kalau
ketiganya gagal, kita tetap menyimpan teks ternormalisasi + hash, dan struktur
bisa digali ulang dari arsip kapan saja.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field

from bs4 import BeautifulSoup

from .adapters import get_adapter

CURRENCY_SYMBOLS = {
    "$": "USD", "US$": "USD", "USD": "USD",
    "€": "EUR", "EUR": "EUR",
    "£": "GBP", "GBP": "GBP",
    "rp": "IDR", "IDR": "IDR",
    "¥": "JPY", "JPY": "JPY",
    "A$": "AUD", "C$": "CAD", "S$": "SGD",
}

PRICE_RE = re.compile(
    r"(?P<cur>US\$|A\$|C\$|S\$|\$|€|£|¥|USD|EUR|GBP|IDR|Rp)\s?"
    # Sampai 6 desimal: harga API per-token memang sehalus itu. Dengan batas
    # 2 desimal, $0.00012 dan $0.00015 sama-sama terbaca $0.00 — kenaikan 25%
    # jadi tak terlihat sama sekali (terlihat di voyage-ai, 04/09/2026).
    # Alternatif pertama HARUS memuat kelompok ribuan ber-koma (`+`, bukan `*`).
    # Dengan `*` ia cocok tanpa koma sama sekali, dan karena regex mengambil
    # alternatif pertama yang cocok, angka tanpa koma terpotong di digit ke-3:
    # `$1500` terbaca 150, `$ 1121` terbaca 112, `$1343` terbaca 134.
    # Ditemukan saat audit 10/09/2026; tiga angka salah ikut terbit di halaman
    # publik (Xata 8xlarge $112 padahal $1121 — $1,536/jam x 730 jam;
    # Paperspace V100 $134 padahal $1343; Synthesia Studio Avatars $100
    # padahal $1000). Angka tanpa koma kini ditangani alternatif kedua, utuh.
    # A/B pada 573 arsip mentah yang sama persis (27/08-15/09): hanya 3 target,
    # 10 nilai, dan tidak satu pun peristiwa harga lama yang lahir dari cacat
    # ini — nilainya salah secara TETAP, jadi tidak pernah memicu sinyal palsu
    # maupun menutupi pergerakan sungguhan.
    r"(?P<amt>\d{1,3}(?:,\d{3})+(?:\.\d{1,6})?|\d+(?:\.\d{1,6})?)"
    r"(?P<suffix>\s?[kKmM]\b)?",
    re.I,
)

# Satuan WAKTU dicari lebih dulu dan terpisah dari satuan non-waktu. Kalau
# satu kartu memuat keduanya ("$20 /month ... $0.10 /GB"), yang dipakai tetap
# satuan waktunya — tanpa pemisahan ini, satuan yang sudah benar hari ini bisa
# berubah hanya karena kosakatanya diperluas. (Diukur 05/10/2026.)
PERIOD_RE = re.compile(
    r"(?:/|per\s+)\s*(month|mo\b|year|yr\b|annually|seat|user|member|editor|"
    r"credit|request|hour|hr\b|day|"
    r"gpu-?\s?hour|gpu-?\s?hr\b|vcpu-?\s?hour|vcpu-?\s?hr\b|node-?\s?hour|"
    r"minute|min\b|second|sec\b)",
    re.I,
)

# Satuan NON-waktu, dipakai hanya kalau kartu tidak menyebut satuan waktu sama
# sekali. Halaman harga API dan penyimpanan memakai satuan ini, dan selama ini
# barisnya tampil "not stated" di halaman publik — 471 dari 934 baris paket
# (diukur 05/10/2026). Daftarnya disusun dari frasa yang BENAR-BENAR muncul di
# arsip, bukan dikarang.
PERIOD_UNIT_RE = re.compile(
    r"(?:/|per\s+)\s*(gib\b|gb\b|tb\b|image|invocation|authorization|"
    r"invoice|message|token)",
    re.I,
)

FREE_RE = re.compile(r"^\s*(free|gratis|\$0(?:\.00)?|no cost)\s*$", re.I)

# Penanda gratis yang sah letaknya di slot harga — dekat nama paket, di bagian
# atas kartu. Bukan terkubur di tabel fitur di bawahnya.
_FREE_AT_TOP_RE = re.compile(r"\b(free|gratis)\b|\$\s?0(?:\.00)?\b", re.I)
_FREE_TOP_CHARS = 100


# "Free", "Free plan", "Free for 14 days" — nama yang menyatakan dirinya
# gratis. Batas kata penting: "Freelancer" bukan pernyataan gratis.
_FREE_NAME_RE = re.compile(r"^\s*(free|gratis)\b", re.I)


def _free_in_price_slot(card_text: str) -> bool:
    """Kartu ini benar-benar menyatakan dirinya gratis?

    Tanpa pemeriksaan ini, satu elemen "Free" yang nyasar di dalam tabel
    perbandingan membuat SELURUH paket terbaca gratis walau kartunya tidak
    memuat harga sama sekali. Itulah yang membuat Mailchimp bolak-balik
    "$20 -> Free -> $20" selama sepekan dan mengisi separuh metrik gerbang
    dengan perubahan yang tidak pernah terjadi.
    """
    return bool(_FREE_AT_TOP_RE.search((card_text or "")[:_FREE_TOP_CHARS]))

NAME_HINT_RE = re.compile(r"title|name|plan|tier|heading|header", re.I)

_BAD_NAME_RE = re.compile(
    r"^\s*(get started|start free|contact sales|talk to sales|sign up|try |"
    r"learn more|compare|see all|buy now|choose|select|upgrade|book a demo|"
    # Judul penyambung antar-kolom tabel perbandingan, bukan nama paket.
    # Snapshot 29/08 mencatat "Everything in Pro and:" sebagai paket dihapus.
    r"everything in|includes everything|all features|plus everything|up to |save |discount|limited time|promo)",
    re.I,
)


# Judul bagian halaman harga yang bukan nama paket. Snapshot 01/09 mencatat
# "Pricing" (redis) dan "Let's talk numbers" (redis) sebagai paket baru/hilang.
# Dicocokkan UTUH atau sebagai awalan ajakan bicara — bukan pencarian bebas,
# supaya paket sah seperti "Pricing Pro" tidak ikut tersaring.
_GENERIC_HEADING_RE = re.compile(
    r"^\s*(?:"
    r"pricing|pricing plans?|plans?|our plans?|all plans?|compare plans?|compare|"
    r"features?|faq|frequently asked questions|questions?|overview|summary|"
    r"pricing details|how it works|why us|resources|documentation|docs|blog|"
    r"contact|contact us|support|sales"
    r")\s*$"
    r"|^\s*(?:let'?s talk|talk to|need more|still have|got questions|"
    r"ready to|not sure)\b"
    # Judul KALKULATOR biaya, bukan paket (07/12/2026). Angka di dekatnya
    # berasal dari isian contoh kalkulator atau dari bagian sebelahnya, jadi
    # setiap kali tata letaknya bergeser "harganya" melompat. Sapuan seluruh
    # changes.jsonl: 6 vendor, 11 peristiwa, 5 di antaranya catatan
    # price_change palsu yang harus dikoreksi tangan — "Estimate your cost" cockroachdb
    # $0.023 <-> $400 bolak-balik 02/12, 04/12, 06/12; langchain "Estimate
    # your monthly usage" 02/10; clickhouse "Estimate your monthly cost"
    # 30/09; juga northflank, murf, posthog ("Estimated total").
    # Lihat juga _plan_name: kartu berjudul kalkulator ditolak UTUH.
    r"|^\s*(?:estimated?|calculate)\b",
    re.I,
)

_KALKULATOR_RE = re.compile(r"^\s*(?:estimated?|calculate)\b", re.I)


# Pecahan kalimat yang sempat tercatat sebagai nama paket (openrouter, 02/09).
# Nama yang BERAKHIR dengan "pricing/harga" adalah judul bagian, bukan produk:
# "On-Demand GPU Pricing", "Usage pricing", "Standard pricing". Sapuan seluruh
# arsip 10/09/2026 menemukan 20 baris seperti ini di 12 situs — tidak satu pun
# yang benar-benar paket. Sengaja hanya di AKHIR nama, supaya paket sah seperti
# "Pricing Pro" tetap lolos.
_HEADING_TAIL_RE = re.compile(r"\b(pricing|prices|harga)\s*$", re.I)


_FRAGMENTS = {
    "by", "and", "or", "the", "a", "an", "per", "from", "to", "for", "with",
    "in", "on", "at", "of", "up", "new", "more", "all", "each",
}


def clean_plan_name(name: str) -> str:
    """Rapikan sebelum dipakai maupun sebelum divalidasi.

    Tanda baca menggantung membuat nama yang sama terbaca berbeda antar hari
    ("Single Sign-On -" vs "Single Sign-On") lalu tercatat sebagai paket
    hilang + paket baru, padahal tidak terjadi apa-apa.
    """
    return re.sub(r"\s+", " ", (name or "")).strip(" \t-–—:·|")


def _plausible_plan_name(name: str) -> bool:
    """Saringan terakhir sebelum sesuatu diakui sebagai nama paket.

    Penambahan/penghapusan paket dihitung sebagai `price_change` — metrik yang
    menentukan gerbang bulan ke-3. Kalau judul bagian atau nama model ikut
    terbaca sebagai paket, metrik itu jadi menggelembung dan gerbangnya
    kehilangan arti. Lebih baik kehilangan satu paket asli daripada
    memasukkan sepuluh yang palsu.
    """
    n = clean_plan_name(name)
    if not (1 < len(n) <= 48):
        return False
    if n.lower() in _FRAGMENTS:            # "by", "and", "per" — pecahan kalimat
        return False
    if n.endswith(":"):                    # "Everything in Pro and:"
        return False
    if n.endswith("?"):                    # "How much does SonarQube cost?"
        return False                       # pertanyaan FAQ, bukan paket
    if PRICE_RE.search(n):                 # "$4.00" terbaca sebagai nama
        return False
    if _BAD_NAME_RE.match(n):
        return False
    if not re.search(r"[A-Za-z]", n):      # angka atau simbol saja
        return False
    if len(n.split()) > 5:                 # nama paket bukan kalimat
        return False
    if _GENERIC_HEADING_RE.match(n):       # "Pricing", "Let's talk numbers"
        return False
    if _HEADING_TAIL_RE.search(n):         # "On-Demand GPU Pricing"
        return False
    return True

PERIOD_CANON = {
    "mo": "month", "month": "month",
    "minute": "minute", "min": "minute", "second": "second", "sec": "second",
    "gpu-hour": "gpu-hour", "gpuhour": "gpu-hour", "gpu hour": "gpu-hour",
    "gpu-hr": "gpu-hour", "gpu hr": "gpu-hour", "gpuhr": "gpu-hour",
    "vcpu-hour": "vcpu-hour", "vcpu hour": "vcpu-hour",
    "vcpu-hr": "vcpu-hour", "vcpu hr": "vcpu-hour", "vcpuhr": "vcpu-hour",
    "node-hour": "node-hour", "node hour": "node-hour", "nodehour": "node-hour",
    "gib": "GB", "gb": "GB", "tb": "TB",
    "image": "image", "invocation": "invocation",
    "authorization": "authorization", "invoice": "invoice",
    "message": "message", "token": "token",
    "yr": "year", "year": "year", "annually": "year",
    "seat": "seat", "user": "user", "member": "user", "editor": "user",
    "credit": "credit", "request": "request",
    "hour": "hour", "hr": "hour", "day": "day",
}


@dataclass
class Plan:
    name: str
    price_raw: str = ""
    amount: float | None = None
    currency: str | None = None
    period: str | None = None
    features: list[str] = field(default_factory=list)
    # Harga LAIN yang berdiri di slot harga yang sama (mis. harga coret di
    # atas harga berlaku). Bukan untuk ditampilkan — hanya bahan bagi
    # pembanding supaya tidak menyebut "harga berubah" ketika yang berpindah
    # hanyalah angka mana yang kebetulan berdiri paling depan. Lihat
    # diff.diff_plans dan §30 SERAH-TERIMA.
    slot_prices: list[float] = field(default_factory=list)
    # Satuan yang tertulis TEPAT SETELAH harga ("$0.023 per GB"), atau None.
    # `period` di atas diambil dari seluruh kartu, jadi "/month" yang jauh di
    # bawah ("1 GB / month included") bisa menempel ke harga per-GB. Audit
    # 02/01/2027: Vercel "Blob $0.023 per month", Twilio "SMS $0.0093 per
    # month", Stripe "Radar $0.05 per month" tayang begitu di halaman publik.
    # Field ini HANYA untuk ditampilkan. `period` tidak diubah sedikit pun:
    # pembanding, penjaga satuan, dan kunci dedupe tetap memakai yang lama,
    # jadi tidak ada satu peristiwa pun yang lahir dari penambahan ini
    # (sama seperti `slot_prices` 28/09).
    unit_near: str | None = None


SLOT_JANGKAUAN = 40
# Seberapa jauh setelah harga sebuah satuan masih dianggap milik harga itu.
SATUAN_JANGKAUAN = 32
# Seberapa jauh SEBELUM harga sebuah label satuan masih dianggap miliknya
# ("Per hour of audio $0.116", "(per agent/month) $19").
SATUAN_JANGKAUAN_DEPAN = 48


def satuan_dekat(text: str) -> str | None:
    """Satuan yang menempel pada harga PERTAMA di teks kartu, atau None.

    Harga lain yang berdiri di slot yang sama dilewati ("$29 $19 per seat"),
    lalu dicari satuan di awal sisa teksnya. Pencarian berhenti di harga
    berikutnya yang sudah dipisah kata lain: satuan di belakangnya milik
    harga itu, bukan milik harga pertama. Kalau sesudah harga tidak ada
    satuan, label tepat SEBELUM harga dipakai (lihat di bawah).
    """
    teks = text or ""
    m = PRICE_RE.search(teks)
    if not m:
        return None
    ujung = m.end()
    for lain in PRICE_RE.finditer(teks, ujung):
        if re.search(r"[A-Za-z0-9]", teks[ujung:lain.start()]):
            break
        ujung = lain.end()
    sisa = teks[ujung:ujung + SATUAN_JANGKAUAN]
    # Berhenti di ANGKA berikutnya, harga ataupun bukan: pada "$0.40 per 1M
    # writes, 200k / month included" kata "month" milik kuota, bukan milik
    # harganya. Lebih baik "not stated" daripada satuan pinjaman.
    berikut = re.search(r"\d", sisa)
    if berikut:
        sisa = sisa[:berikut.start()]
    cocok = [x for x in (PERIOD_RE.search(sisa), PERIOD_UNIT_RE.search(sisa))
             if x]
    if cocok:
        return _canon_period(min(cocok, key=lambda x: x.start()).group(1))
    # Tidak ada satuan sesudah harga. Baris tabel sering menulis satuannya
    # sebagai LABEL tepat sebelum harga: "Per hour of audio $0.116",
    # "Annual subscription (per agent/month) $19". Diterima hanya bila di
    # antara label dan harga TIDAK ada angka sama sekali — "1M / month
    # included Starting at $0.40" adalah kuota, bukan satuan harganya.
    depan = teks[max(0, m.start() - SATUAN_JANGKAUAN_DEPAN):m.start()]
    if re.search(r"\d", depan):
        return None
    terdekat = None
    for pola in (PERIOD_RE, PERIOD_UNIT_RE):
        for x in pola.finditer(depan):
            if terdekat is None or x.end() > terdekat.end():
                terdekat = x
    return _canon_period(terdekat.group(1)) if terdekat else None


def harga_satu_slot(text: str) -> list[float]:
    """Semua angka harga yang berdempetan dengan harga pertama kartu.

    SonarSource 24/09-27/09/2026 memasang harga coret DI ATAS harga berlaku:
    "Starts at | $68 | $34 | monthly". Pembaca mengambil angka pertama, jadi
    setiap kali vendor memasang atau melepas harga coret itu tercatat sebagai
    perubahan harga — 6 peristiwa palsu dalam 4 hari, padahal harga
    sesungguhnya tidak pernah bergerak.

    Yang dikumpulkan di sini hanya angka yang jaraknya <= SLOT_JANGKAUAN
    karakter dari harga pertama, jadi harga fitur yang jauh di bawah kartu
    ("$0.10 per extra seat") tidak ikut. Angkanya TIDAK dipakai untuk
    menggantikan harga yang ditampilkan — menebak angka mana yang benar
    terbukti berbahaya (diukur pada 791 arsip: 220 kejadian, sebagian besar
    sel tabel dan pasangan bulanan/tahunan, lihat §27). Ini hanya penanda
    bahwa slotnya memuat lebih dari satu angka.
    """
    teks = text or ""
    m = PRICE_RE.search(teks)
    if not m:
        return []
    out: list[float] = []
    ujung = m.start()
    for lain in PRICE_RE.finditer(teks):
        if lain.start() > ujung:
            # Dua harga dianggap berdiri di SATU slot hanya kalau di antara
            # keduanya tidak ada satu pun huruf atau angka lain — hanya spasi
            # dan tanda baca. Ini yang memisahkan harga coret dari dua METRIK
            # berbeda yang kebetulan berdekatan.
            #
            # Diukur 28/09/2026: versi pertama aturan ini memakai jarak 40
            # karakter dan ikut menelan 13 pergerakan GPU Vast.ai yang NYATA,
            # karena barisnya berbunyi "from $0.40 /hr median $0.67/hr" —
            # "from" dan "median" adalah dua ukuran berbeda, bukan harga coret.
            # Dengan syarat "tanpa huruf di antaranya", baris Vast.ai tidak
            # tersentuh sama sekali dan SonarSource tetap tertangkap
            # ("Starts at | $68 | $34 | monthly").
            antara = teks[ujung:lain.start()]
            if any(c.isalnum() for c in antara):
                break
            if lain.start() - ujung > SLOT_JANGKAUAN:
                break
        try:
            nilai = float(lain.group("amt").replace(",", ""))
        except (TypeError, ValueError):
            continue
        if nilai not in out:
            out.append(nilai)
        ujung = lain.end()
    return out[:6]


def parse_price(text: str) -> tuple[float | None, str | None, str]:
    m = PRICE_RE.search(text or "")
    if not m:
        return None, None, ""
    cur = CURRENCY_SYMBOLS.get(m.group("cur"), CURRENCY_SYMBOLS.get(
        m.group("cur").upper(), None))
    amt_s = m.group("amt").replace(",", "")
    try:
        amt = float(amt_s)
    except ValueError:
        return None, cur, m.group(0)
    suffix = (m.group("suffix") or "").strip().lower()
    if suffix == "k":
        amt *= 1_000
    elif suffix == "m":
        amt *= 1_000_000
    return amt, cur, m.group(0).strip()


def _canon_period(kata: str) -> str:
    bersih = re.sub(r"[\s-]+", "-", kata.lower().strip().rstrip("."))
    return (PERIOD_CANON.get(kata.lower().rstrip("."))
            or PERIOD_CANON.get(bersih)
            or PERIOD_CANON.get(bersih.replace("-", ""))
            or bersih)


def parse_period(text: str) -> str | None:
    """Satuan apa adanya dari halaman. Waktu diutamakan; yang tidak tertulis
    tetap dibiarkan kosong — tidak pernah ditebak."""
    m = PERIOD_RE.search(text or "")
    if m:
        return _canon_period(m.group(1))
    m = PERIOD_UNIT_RE.search(text or "")
    if m:
        return _canon_period(m.group(1))
    return None


# --------------------------------------------------------------------------- #
# 2. JSON-LD
# --------------------------------------------------------------------------- #
def _iter_jsonld(raw_html: str):
    # script sudah dibuang dari soup bersih, jadi baca dari HTML mentah.
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        raw_html, re.I | re.S,
    ):
        block = m.group(1).strip()
        try:
            data = json.loads(block)
        except Exception:  # noqa: BLE001
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))


def extract_jsonld(raw_html: str) -> list[Plan]:
    plans: list[Plan] = []
    for node in _iter_jsonld(raw_html):
        t = node.get("@type")
        types = t if isinstance(t, list) else [t]
        types = [str(x).lower() for x in types if x]
        if not any(x in ("offer", "aggregateoffer", "product", "service") for x in types):
            continue
        offers = node.get("offers")
        candidates = []
        if offers:
            candidates = offers if isinstance(offers, list) else [offers]
        elif "price" in node or "lowPrice" in node:
            candidates = [node]
        for off in candidates:
            if not isinstance(off, dict):
                continue
            price = off.get("price") or off.get("lowPrice")
            if price in (None, ""):
                continue
            try:
                amount = float(str(price).replace(",", ""))
            except ValueError:
                continue
            name = (off.get("name") or node.get("name") or "").strip()
            if not name:
                continue
            plans.append(Plan(
                name=name[:80],
                price_raw=str(price),
                amount=amount,
                currency=off.get("priceCurrency") or node.get("priceCurrency"),
                period=_jsonld_period(off),
            ))
    return _dedupe(plans)


def _jsonld_period(off: dict) -> str | None:
    spec = off.get("priceSpecification")
    if isinstance(spec, dict):
        unit = spec.get("billingDuration") or spec.get("unitText")
        if unit:
            return str(unit).lower()
    return None


# --------------------------------------------------------------------------- #
# 3. Heuristik DOM
# --------------------------------------------------------------------------- #
def _card_for(node, max_up: int = 8):
    """Naik dari elemen berisi harga sampai ketemu wadah seukuran 'kartu paket'.

    Ambil wadah TERKECIL yang punya judul. Versi sebelumnya terus naik dan
    memilih wadah terbesar, sehingga kartu ringkas seperti
    "Starter / Free / 1 project" tertelan oleh grid induknya dan namanya
    terbaca dari judul halaman.
    """
    cur = node
    with_list = None
    loose = None
    for _ in range(max_up):
        if cur is None or cur.name in (None, "body", "html"):
            break
        text = cur.get_text(" ", strip=True)
        n = len(text)
        if n > 2500:
            break
        if n >= 12:
            if cur.find(["h1", "h2", "h3", "h4", "h5", "h6"]) is not None:
                return cur
            if with_list is None and cur.find("li") is not None:
                with_list = cur
            if loose is None and n >= 40:
                loose = cur
        cur = cur.parent
    return with_list or loose


def _plan_name(card) -> str:
    """Kembalikan "" kalau tidak ada kandidat yang meyakinkan — bukan tebakan."""
    # Kartu yang JUDUL PERTAMANYA judul kalkulator adalah kalkulator, bukan
    # paket — ditolak utuh. Kalau hanya judulnya yang ditolak, pencarian di
    # bawah memungut teks lain dari kartu yang sama sebagai nama: uji ulang
    # seluruh arsip 07/12 menemukan "Copy markdown" (cockroachdb) dan
    # "LangSmith Usage Calculator" (langchain) dengan angka kalkulator yang
    # sama — kesalahan yang sama dengan nama yang lain.
    judul = card.find(["h1", "h2", "h3", "h4", "h5", "h6"])
    pertama = (judul.get_text(" ", strip=True) if judul is not None
               else card.get_text("\n", strip=True).split("\n")[0])
    if _KALKULATOR_RE.match(clean_plan_name(pertama)):
        return ""
    for tag in card.find_all(["h1", "h2", "h3", "h4", "h5", "h6"], limit=4):
        t = tag.get_text(" ", strip=True)
        if _plausible_plan_name(t):
            return clean_plan_name(t)
    for tag in card.find_all(attrs={"class": NAME_HINT_RE}, limit=8):
        t = tag.get_text(" ", strip=True)
        if _plausible_plan_name(t):
            return clean_plan_name(t)
    # Cadangan: baris pertama kartu — TETAP harus lolos saringan yang sama.
    # Versi lama mengembalikan baris pertama apa adanya, dan itulah yang
    # memasukkan "$4.00" sebagai nama paket pada snapshot 29/08.
    first = card.get_text("\n", strip=True).split("\n")[0]
    return clean_plan_name(first) if _plausible_plan_name(first) else ""


def _features(card, limit: int = 25) -> list[str]:
    out = []
    for li in card.find_all("li", limit=limit * 2):
        t = li.get_text(" ", strip=True)
        if t and 2 < len(t) <= 200:
            out.append(t)
        if len(out) >= limit:
            break
    return out


def _grid_harga(card, batas: int = 400) -> list:
    """Wadah 'tabel yang dibuat dari <div>': anak-anaknya seragam dan berharga.

    Nebius 23/09/2026 memakai grid <div> untuk tabel harga GPU-nya — nol
    elemen <table> di seluruh halaman — sehingga pemeriksaan 18/09 (kartu yang
    harganya hanya ada di dalam <table>) tidak menangkapnya. Kartu
    "NVIDIA GPU Instances" mengambil angka sel pertama, dan ketika vendor
    menghapus kolom "Preemptible" angka itu berpindah sendiri: tercatat
    +82% padahal tidak ada harga yang bergerak.

    Yang dicari STRUKTURAL, bukan nama kelas: sebuah wadah dengan >= 4 anak
    langsung yang ragam tanda strukturnya (tag + kelas) paling banyak 2, dan
    mayoritas anak itu (minimal 3) memuat harga. Baris tabel memang seperti
    itu; kartu paket yang berjajar tidak, karena tiap kartu membawa judul,
    daftar fitur, dan tombolnya sendiri sehingga ragamnya lebih besar —
    dan kalaupun ikut terdeteksi, kartu yang punya harga DI LUAR grid tetap
    diterima oleh pemanggil di bawah.
    """
    out = []
    for el in card.find_all(True, limit=batas):
        anak = [c for c in el.find_all(recursive=False) if c.name]
        if len(anak) < 4:
            continue
        tanda = {(c.name, " ".join(sorted(c.get("class") or []))) for c in anak}
        if len(tanda) > 2:
            continue
        berharga = sum(1 for c in anak
                       if PRICE_RE.search(c.get_text(" ", strip=True)))
        if berharga >= 3 and berharga * 2 >= len(anak):
            out.append(el)
    return out


def _teks_di_luar_tabel(card) -> str:
    """Teks kartu tanpa isi <table> DAN tanpa grid harga berbasis <div>."""
    if card.find("table") is None and not _grid_harga(card):
        return card.get_text(" ", strip=True)
    salinan = BeautifulSoup(str(card), "lxml")
    for t in salinan.find_all("table"):
        t.decompose()
    for g in _grid_harga(salinan):
        g.decompose()
    return salinan.get_text(" ", strip=True)


def _teks_tanpa_tabel(card) -> str:
    """Teks kartu TANPA isi <table> di dalamnya.

    Dipakai untuk menjawab satu pertanyaan struktural: angka harga kartu ini
    datang dari kartunya sendiri, atau dari baris pertama sebuah tabel yang
    kebetulan ada di dalamnya?
    """
    if card.find("table") is None:
        return card.get_text(" ", strip=True)
    # Salinan, supaya soup aslinya tidak dirusak — pelajaran 10.1.
    salinan = BeautifulSoup(str(card), "lxml")
    for t in salinan.find_all("table"):
        t.decompose()
    return salinan.get_text(" ", strip=True)


def extract_dom(soup: BeautifulSoup) -> list[Plan]:
    body = soup.body or soup
    seen_cards: set[int] = set()
    plans: list[Plan] = []

    # Kumpulkan kandidat dalam urutan dokumen supaya urutan paket masuk akal.
    candidates: list[tuple] = []
    for string in body.find_all(string=True):
        parent = string.parent
        if parent is None:
            continue
        if PRICE_RE.search(string):
            candidates.append((parent, False))
        elif FREE_RE.match(string):
            # elemen yang isinya PERSIS "Free"/"$0" -> penanda paket gratis.
            # "Start free trial" tidak lolos karena regex-nya di-anchor.
            candidates.append((parent, True))

    # Kuota kartu. Kartu yang DITOLAK tetap menghabiskan kuotanya, supaya
    # penolakan tidak diam-diam membuka tempat bagi kartu lain di bawahnya.
    # Tanpa ini, perbaikan yang seharusnya hanya MENGURANGI justru memunculkan
    # 61 "paket" baru di 17 situs (mis. gemini "Input price", "Charged for") —
    # sumber derau baru, persis yang ingin dihindari. Diukur 18/09/2026.
    terpakai = 0
    for node, is_free in candidates:
        card = _card_for(node)
        if card is None or id(card) in seen_cards:
            continue
        seen_cards.add(id(card))

        card_text = card.get_text(" ", strip=True)
        amount, currency, raw = parse_price(card_text)
        if amount is None:
            # Tidak ada harga di kartu ini. Jangan menebak: "harga tidak
            # ditemukan" bukan "harganya nol". Menebaknya sebagai Free akan
            # tercatat besok sebagai penurunan harga 100% yang tidak pernah
            # terjadi.
            if not is_free or not _free_in_price_slot(card_text):
                continue
            amount, raw = 0.0, "Free"

        # Judul bagian yang memuat TABEL harga bukan paket. Angkanya diambil
        # dari baris pertama tabel, jadi ia bergerak setiap kali vendor
        # menambah baris atau menukar kolom — padahal tidak ada harga yang
        # berubah. Terjadi TIGA KALI pada fireworks-ai dengan kartu yang sama
        # "Serverless Training API" / "On demand deployments":
        #   01/09 $0.66 -> $1.86  (baris pertama tabel dihapus vendor)
        #   16/09 $1.86 -> $4.86  (model baru disisipkan di baris teratas)
        #   18/09 $7.00 -> $0.134 (kolom tabel berubah jadi per-menit)
        # Ketiganya palsu dan ketiganya sudah dikoreksi.
        #
        # Pemeriksaan ini STRUKTURAL, bukan daftar kata: kalau kartu punya
        # tabel dan harganya hanya ada DI DALAM tabel itu, yang kita pegang
        # bukan kartu paket melainkan bagian halaman. Angkanya tidak hilang —
        # tabelnya tetap dibaca terpisah sebagai baris model (modeltable.py),
        # tempat yang memang benar untuknya.
        if card.find("table") is not None or _grid_harga(card):
            luar = _teks_di_luar_tabel(card)
            if parse_price(luar)[0] is None and not (
                    is_free and _free_in_price_slot(luar)):
                terpakai += 1
                if terpakai >= 20:
                    break
                continue

        name = _plan_name(card)
        if not name or name == "?":
            continue
        # Kartu yang namanya menyatakan gratis tapi berharga adalah kartu yang
        # harganya terambil dari tetangganya. Ini pemeriksaan konsistensi di
        # dalam SATU snapshot, bukan daftar kata terlarang: nama kartu
        # bertentangan dengan angka kartu itu sendiri.
        #
        # Ditemukan 07/09 lewat Mailchimp: "Free for 14 days" kemarin Free,
        # hari ini $20 — tercatat sebagai perubahan harga yang tidak pernah
        # terjadi. Sapuan seluruh arsip menemukan 13 kartu serupa di 8 situs
        # (airtable "Free" $20, github-copilot "Free plan" $15, newrelic
        # "Free" $49), semuanya salah, dan semuanya bom waktu yang sama.
        if _FREE_NAME_RE.match(name) and amount and amount > 0:
            continue
        plans.append(Plan(
            name=name,
            price_raw=raw,
            amount=amount,
            currency=currency,
            period=parse_period(card_text),
            features=_features(card),
            slot_prices=harga_satu_slot(card_text),
            unit_near=satuan_dekat(card_text),
        ))
        terpakai += 1
        if terpakai >= 20:
            break

    return _dedupe(plans)


# --------------------------------------------------------------------------- #
# Tabel harga (penting untuk halaman harga API per-token)
# --------------------------------------------------------------------------- #
def extract_tables(soup: BeautifulSoup, max_tables: int = 20,
                   max_rows: int = 80, max_cols: int = 12) -> list[dict]:
    """Tabel harga yang disimpan ke rekaman, bahan untuk modeltable.py.

    Batasnya 8 sampai 08/10/2026, padahal `modeltable.MAX_TABLES` sudah 20 —
    jadi 12 tabel teratas percuma: pembacanya siap, pengumpannya yang menahan.
    Akibatnya DeepInfra hanya terbaca 28 dari 56 model, dan seluruh tabel
    fine-tuning Together AI tidak pernah terlihat.

    A/B pada seluruh arsip mentah: **0 paket berubah, 0 paket muncul/hilang,
    0 baris model lama hilang atau berubah nilainya** — murni menambah 83
    baris model di 5 situs (together-ai 44, deepinfra 28, openai-api 5,
    deepgram 3, perplexity-api 3). Karena tidak satu angka lama pun berubah,
    PARSER_VERSION tidak naik.
    """
    tables = _tabel_asli(soup, max_tables, max_rows, max_cols)
    if len(tables) < max_tables:
        tables.extend(_tabel_grid(soup, max_tables=min(MAX_TABEL_GRID,
                                                       max_tables - len(tables)),
                                  max_rows=max_rows, max_cols=max_cols))
    return tables


# Batas tabel-grid per halaman. Sengaja kecil: ia hanya pelengkap untuk
# halaman yang MENINGGALKAN <table>, bukan sumber utama.
MAX_TABEL_GRID = 6
# Sel yang berisi angka harga. Dipakai untuk menolak grid yang kebetulan
# berbentuk tabel tapi tidak memuat harga sama sekali (menu, daftar fitur).
_SEL_HARGA_RE = re.compile(r"[$€£¥]\s?\d|\d+[.,]\d{2,}")
_LEWATI_TAG = {"script", "style", "noscript", "svg", "path", "br", "hr"}
_TAG_TABEL = {"table", "thead", "tbody", "tfoot", "tr"}


def _rapikan_sel(teks: str) -> str:
    """"Beam Beam" -> "Beam".

    Halaman responsif sering memuat DUA salinan sel yang sama di dalam satu
    sel — satu untuk layar lebar, satu untuk ponsel, salah satunya
    disembunyikan CSS (`hidden md:flex`). Pembaca HTML tidak melihat CSS, jadi
    teksnya terbaca dua kali. Syaratnya sengaja ketat: hanya dua bagian yang
    SAMA PERSIS dan dipisah tepat satu spasi, supaya nama seperti
    "NVIDIA HGX B300" tidak ikut terpotong.
    """
    t = (teks or "").strip()
    if len(t) % 2 == 1:
        tengah = len(t) // 2
        if t[tengah] == " " and t[:tengah] == t[tengah + 1:]:
            return t[:tengah]
    return t


def _tabel_grid(soup: BeautifulSoup, *, max_tables: int, max_rows: int,
                max_cols: int) -> list[dict]:
    """Tabel harga yang dibangun dari GRID DIV, bukan elemen `<table>`.

    Kenapa ini ada. 23/10/2026 dua vendor sekaligus membuang `<table>` dari
    halaman harganya dan menggantinya dengan grid div:
      fal.ai        5 tabel -> 0, dan 86 baris model menguap dalam semalam
      fireworks-ai  4 tabel -> 0, 20 baris model menguap
    Angkanya MASIH ADA di HTML statis — hanya bungkusnya yang berubah. Tanpa
    pembaca ini, arsip kehilangan sumber sinyal per-baris terbesarnya tanpa
    satu pun vendor mengubah harga.

    Penandanya STRUKTURAL, bukan daftar nama kelas CSS (kelas berbeda di tiap
    vendor dan basi dalam sebulan): satu induk yang anak-anaknya berjumlah
    sama persis, 2-12 kolom, minimal tiga baris, mayoritas barisnya memuat
    angka harga, dan baris pertamanya TIDAK memuat harga (itu baris judul —
    tanpa judul kolom, `modeltable` tidak punya cara menamai angkanya).

    Syarat terakhir yang paling menentukan: BARIS JUDULNYA harus dikenali
    `modeltable._find_header` sebagai judul sungguhan, dan harus baris
    pertama. Diukur 26/10 pada seluruh arsip, tanpa syarat ini masuklah
    "tabel" tanpa judul yang kolomnya dinamai menurut POSISI ("kolom 4"), dan
    posisi adalah hal yang paling sering bergeser: Nebius 23/09 melahirkan 9
    "perubahan harga" yang seluruhnya hanya angka yang bergeser satu kolom
    ($7.15 pindah dari kolom 5 ke kolom 4). Kolom tanpa nama tidak bisa
    dibandingkan antar hari — sama persis dengan alasan penjaga mata uang,
    satuan, dan nama paket ganda.
    """
    from .modeltable import _find_header

    hasil: list[dict] = []
    if max_tables <= 0:
        return hasil
    for induk in (soup.body or soup).find_all(True):
        # `<table>` sudah dibaca pembaca aslinya. Tanpa penjaga ini, tabel
        # sungguhan ikut terbaca DUA KALI (tabel dan "grid"), karena <table>
        # dengan anak <tr> berjumlah sel sama persis memenuhi syarat grid.
        if induk.name in _TAG_TABEL or induk.find_parent("table") is not None:
            continue
        anak = [c for c in induk.find_all(recursive=False)
                if c.name not in _LEWATI_TAG]
        if len(anak) < 3 or len(anak) > max_rows + 4:
            continue
        baris: list[list[str]] = []
        lebar: int | None = None
        for c in anak:
            sel = [_rapikan_sel(x.get_text(" ", strip=True)[:160])
                   for x in c.find_all(recursive=False)
                   if x.name not in _LEWATI_TAG]
            if not any(sel):
                continue
            if lebar is None:
                lebar = len(sel)
            if len(sel) != lebar:
                baris = []
                break
            baris.append(sel)
        if not baris or lebar is None or not (2 <= lebar <= max_cols):
            continue
        if len(baris) < 3:
            continue
        berharga = [b for b in baris if any(_SEL_HARGA_RE.search(s) for s in b)]
        # Mayoritas baris DATA harus memuat harga, dan minimal dua baris.
        if len(berharga) < 2 or len(berharga) * 2 < len(baris) - 1:
            continue
        if any(_SEL_HARGA_RE.search(s) for s in baris[0]):
            continue
        if _find_header(baris) != 0:
            continue
        hasil.append({"caption": "", "rows": baris})
        if len(hasil) >= max_tables:
            break
    return hasil


def _tabel_asli(soup: BeautifulSoup, max_tables: int, max_rows: int,
                max_cols: int) -> list[dict]:
    tables = []
    for table in (soup.body or soup).find_all("table", limit=max_tables * 3):
        rows = []
        for tr in table.find_all("tr", limit=max_rows):
            cells = [
                c.get_text(" ", strip=True)[:160]
                for c in tr.find_all(["th", "td"], limit=max_cols)
            ]
            if any(cells):
                rows.append(cells)
        if len(rows) < 2:
            continue
        caption = table.find("caption")
        tables.append({
            "caption": caption.get_text(" ", strip=True)[:120] if caption else "",
            "rows": rows,
        })
        if len(tables) >= max_tables:
            break
    return tables


# --------------------------------------------------------------------------- #
def _dedupe(plans: list[Plan]) -> list[Plan]:
    out, seen = [], set()
    for p in plans:
        key = (p.name.strip().lower(), p.amount, p.period)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def extract(slug: str, soup: BeautifulSoup, raw_html: str) -> dict:
    """Kembalikan dict siap-serialisasi."""
    errors: list[str] = []

    adapter = get_adapter(slug)
    if adapter is not None:
        try:
            plans = adapter(soup, raw_html)
            if plans:
                return _result(plans, f"adapter:{slug}", "high",
                               extract_tables(soup), errors)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"adapter:{slug} gagal: {type(exc).__name__}: {exc}")

    try:
        plans = extract_jsonld(raw_html)
        if len(plans) >= 2:
            return _result(plans, "jsonld", "medium", extract_tables(soup), errors)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"jsonld gagal: {type(exc).__name__}: {exc}")
        plans = []

    jsonld_plans = plans
    try:
        dom_plans = extract_dom(soup)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"dom gagal: {type(exc).__name__}: {exc}")
        dom_plans = []

    if dom_plans:
        conf = "medium" if len(dom_plans) >= 2 else "low"
        return _result(dom_plans, "dom", conf, extract_tables(soup), errors)
    if jsonld_plans:
        return _result(jsonld_plans, "jsonld", "low", extract_tables(soup), errors)

    tables = extract_tables(soup)
    conf = "low" if tables else "none"
    return _result([], "none", conf, tables, errors)


def _result(plans, extractor, confidence, tables, errors) -> dict:
    # Harga per-model dibaca dari tabel yang sama, terlepas dari ekstraktor
    # paket mana yang menang. Keduanya hidup berdampingan: satu halaman bisa
    # punya paket langganan DAN tabel harga per-token sekaligus.
    try:
        from .modeltable import extract_model_tables

        models = extract_model_tables(tables)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"modeltable gagal: {type(exc).__name__}: {exc}")
        models = []

    return {
        "extractor": extractor,
        "confidence": confidence,
        "plans": [asdict(p) for p in plans],
        "models": models,
        "tables": tables,
        "extract_errors": errors,
    }
