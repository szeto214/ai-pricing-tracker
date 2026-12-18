"""Ubah HTML mentah jadi teks yang stabil + hash.

Tujuan utamanya satu: hash yang sama untuk halaman yang isinya sama, meski
markup-nya berubah karena nonce, id acak, atau build hash. Kalau ini gagal,
arsipnya akan penuh "perubahan" palsu dan jadi tidak berguna.
"""

from __future__ import annotations

import gzip
import hashlib
import re
import unicodedata

from bs4 import BeautifulSoup, Comment

_DROP_TAGS = (
    "script", "style", "noscript", "svg", "canvas", "template",
    "iframe", "object", "embed", "link", "meta", "picture", "source",
    "audio", "video", "map", "area",
)

# Wadah yang hampir selalu bising dan tidak ada hubungannya dengan harga.
_DROP_PATTERN = re.compile(
    r"cookie|consent|gdpr|onetrust|osano|cky-|announcement-bar|"
    r"skip-to-content|newsletter-popup|intercom|drift-|hubspot-messages",
    re.I,
)

# Halaman harga sering memuat CONTOH kredensial (connection string, API key
# di potongan kode). Itu bukan rahasia siapa pun — tapi push protection GitHub
# tidak bisa membedakannya, dan satu string semacam itu menolak SELURUH commit
# harian. Satu halaman bising tidak boleh menghapus arsip 67 halaman lain,
# jadi token berbentuk kredensial disamarkan sebelum disimpan.
_SECRETS = [
    re.compile(r"\bpscale_(?:pw|tkn)_[A-Za-z0-9._\-]{16,}", re.I),
    re.compile(r"\bsk-ant-[A-Za-z0-9._\-]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z._\-]{30,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bSG\.[A-Za-z0-9._\-]{20,}"),
    re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    # bentuk umum: <vendor>_<jenis>_<token panjang>
    re.compile(r"\b[A-Za-z][A-Za-z0-9]{1,15}_"
               r"(?:pw|pwd|password|key|token|tkn|secret|api)_"
               r"[A-Za-z0-9._\-]{16,}", re.I),
]

# Token yang berubah tiap muat halaman -> ganti placeholder, jangan dihapus,
# supaya struktur baris tetap sama.
_VOLATILE = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{16,}\b", re.I), "<hex>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b"), "<timestamp>"),
    (re.compile(r"\b\d{10,13}\b"), "<epoch>"),
    # Waktu relatif dari widget "terakhir diperbarui". Nilainya berubah SETIAP
    # HARI hanya karena jam berjalan — voyage-ai tercatat berubah tiga hari
    # berturut-turut hanya karena "11 days ago" menjadi "12 days ago".
    #
    # Kata "ago" adalah penanda yang aman: halaman harga tidak pernah
    # menyatakan harga atau kuota dengan "ago". "Batal dalam 30 hari" atau
    # "retensi 30 hari" tidak memakai kata itu, jadi sinyal yang kita cari
    # tidak ikut tersamarkan.
    (re.compile(r"\b(?:\d+|an?|one)\s+"
                r"(?:second|minute|hour|day|week|month|year)s?\s+ago\b", re.I),
     "<relative-time>"),
]

_WS = re.compile(r"[ \t   ]+")
_MULTI_NL = re.compile(r"\n{3,}")

_PRICE_HINT = re.compile(r"[$€£¥]\s?\d|\bUSD\b|\bEUR\b|\bRp\s?\d")

# Baris yang ISINYA HANYA satu angka bersufiks K/M/B adalah penghitung
# (bintang GitHub, jumlah pengguna, unduhan). Ia berubah tiap hari tanpa ada
# hubungannya dengan harga — firecrawl tercatat "berubah" pada 28/08/2026
# hanya karena 173.1K menjadi 173.4K.
# Syaratnya sengaja ketat: HARUS sendirian di barisnya dan HARUS bersufiks,
# supaya batas kuota seperti "10K requests per month" tidak ikut tersamarkan.
# Perubahan batas kuota justru sinyal yang kita cari, bukan derau.
_COUNTER_LINE = re.compile(r"^\d{1,3}(?:[.,]\d+)?\s?[KMB]\+?$")

_KEEP_ATTRS = {"class", "id", "href", "aria-label", "alt", "title", "itemprop",
               "data-testid"}


def _alive(tag) -> bool:
    """Tag yang sudah di-decompose bersama induknya tidak boleh disentuh lagi.

    bs4 menghancurkan seluruh keturunan saat induknya di-decompose, dan
    `tag.attrs` jadi None. Memanggil .get()/.get_text() pada tag mati itu
    melempar AttributeError dan menggagalkan seluruh target.
    """
    return not getattr(tag, "decomposed", False) and getattr(tag, "attrs", None) is not None


def _decompose_all(tags) -> None:
    """Kumpulkan dulu, baru hancurkan — jangan decompose sambil iterasi."""
    for tag in tags:
        if not _alive(tag):
            continue
        try:
            tag.decompose()
        except Exception:  # noqa: BLE001 — satu tag rusak jangan menjatuhkan target
            pass


def _strip_noise(soup: BeautifulSoup) -> None:
    _decompose_all(list(soup.find_all(_DROP_TAGS)))

    for node in soup.find_all(string=lambda s: isinstance(s, Comment)):
        node.extract()

    _decompose_all(list(soup.find_all(attrs={"hidden": True})))

    # ikon dekoratif; teks harga tidak pernah aria-hidden
    _decompose_all([
        t for t in soup.find_all(attrs={"aria-hidden": "true"})
        if _alive(t) and len(t.get_text(strip=True)) < 40
    ])

    doomed = []
    for tag in soup.find_all(True):
        if not _alive(tag):
            continue
        ident = " ".join(
            filter(None, [tag.get("id") or "", " ".join(tag.get("class") or [])])
        )
        if ident and _DROP_PATTERN.search(ident):
            doomed.append(tag)
    _decompose_all(doomed)

    # Navigasi dan footer adalah perabot situs, bukan isi halaman harga.
    # Label menunya diganti-ganti tanpa ada hubungannya dengan harga —
    # pada 28/08/2026 mistral tercatat "berubah" hanya karena footer-nya
    # berganti dari "Legal" jadi "Company".
    # Footer TETAP dipertahankan kalau di dalamnya ada angka mata uang,
    # karena sebagian situs memang menaruh harga ringkas di sana.
    _decompose_all(list(soup.find_all("nav")))
    _decompose_all([
        f for f in soup.find_all("footer")
        if _alive(f) and not _PRICE_HINT.search(f.get_text(" ", strip=True))
    ])


_LDJSON_TYPE = re.compile(r"ld\+json", re.I)
_MAX_LDJSON_BYTES = 200_000


def _keep_jsonld(soup: BeautifulSoup) -> str:
    """Blok JSON-LD, disimpan untuk arsip — bukan untuk teks maupun hash.

    <script> dibuang sebelum pengarsipan, dan untuk sebagian situs itu berarti
    arsipnya kosong melompong. Arsip jira 29/08 seluruhnya berbunyi
    `<div id="wac-root"></div>`, padahal harga yang kita catat hari itu —
    Standard $7.91, Premium $14.54 — datang dari JSON-LD di halaman yang sama.
    Mencatat angka tanpa menyimpan sumbernya membuat angka itu tidak bisa
    diperiksa ulang, dan arsip yang tidak bisa diperiksa tidak ada gunanya.
    """
    out, size = [], 0
    for tag in soup.find_all("script", attrs={"type": _LDJSON_TYPE}):
        block = str(tag)
        if size + len(block) > _MAX_LDJSON_BYTES:
            break
        out.append(block)
        size += len(block)
    if not out:
        return ""
    text = "\n".join(out)
    for pattern in _SECRETS:                 # aturan yang sama dengan teks
        text = pattern.sub("<secret-redacted>", text)
    return "\n<!-- json-ld disimpan untuk arsip -->\n" + text


def clean_html(raw_html: str) -> tuple[BeautifulSoup, str]:
    """Kembalikan (soup bersih, html bersih untuk arsip)."""
    soup = BeautifulSoup(raw_html, "lxml")
    jsonld = _keep_jsonld(soup)              # sebelum <script> dibuang
    _strip_noise(soup)

    archive = BeautifulSoup(str(soup), "lxml")
    for tag in archive.find_all(True):
        if not _alive(tag):
            continue
        tag.attrs = {k: v for k, v in tag.attrs.items() if k in _KEEP_ATTRS}
    # Arsip mentah wajib disamarkan dengan aturan yang SAMA seperti teks dan
    # JSON-LD. Sampai 14/12/2026 hanya teks & JSON-LD yang disamarkan; HTML
    # arsipnya tidak, sehingga 8 arsip planetscale (27/08 s/d 11/12) menyimpan
    # kredensial basis data contoh yang dipajang vendor apa adanya. Tidak
    # pernah ditolak push protection hanya karena berkasnya gzip — bukan
    # karena aman.
    html = str(archive)
    for pattern in _SECRETS:
        html = pattern.sub("<secret-redacted>", html)
    return soup, html + jsonld


def to_text(soup: BeautifulSoup) -> str:
    body = soup.body or soup
    text = body.get_text("\n")
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("​", "").replace("﻿", "")

    # Urutan penting: samarkan kredensial DULU, sebelum aturan <hex> sempat
    # memotong sebagian token dan menyisakan pecahan yang masih terdeteksi.
    for pattern in _SECRETS:
        text = pattern.sub("<secret-redacted>", text)

    for pattern, repl in _VOLATILE:
        text = pattern.sub(repl, text)

    lines = []
    for line in text.split("\n"):
        line = _WS.sub(" ", line).strip()
        if not line:
            continue
        if _COUNTER_LINE.match(line):
            line = "<count>"
        lines.append(line)

    out = "\n".join(lines)
    return _MULTI_NL.sub("\n\n", out).strip() + "\n"


def sha256(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def gzip_bytes(text: str) -> bytes:
    # mtime=0 supaya berkas gz identik untuk isi identik (git-friendly).
    return gzip.compress(text.encode("utf-8"), compresslevel=9, mtime=0)


ISO_MATA_UANG = re.compile(
    r"\b(USD|EUR|GBP|CAD|AUD|SGD|INR|JPY|BRL|MXN|IDR|CHF|SEK|NZD|HKD)\b")
AWALAN_MATA_UANG = re.compile(
    r"(?<![A-Za-z])(CA\$|A\$|NZ\$|S\$|HK\$|R\$|US\$|\u20ac|\u00a3|\u00a5|\u20b9)")


def petunjuk_mata_uang(text: str) -> list[str]:
    """Mata uang apa saja yang DISEBUT halaman ini, apa pun harganya.

    Bukan daftar kata bermakna kabur, melainkan daftar KODE BAKU ISO 4217 dan
    awalan simbol yang sudah terstandar. Dipakai hanya untuk satu pertanyaan:
    apakah halaman hari ini berbicara dalam mata uang yang sama dengan kemarin?

    29-30/09/2026: kolektor berjalan dari wilayah berbeda, dan monday, suno
    serta sebagian baris Shopify menampilkan harga Kanada dengan simbol "$"
    polos. Mata uang per-paket tetap terbaca USD di kedua sisi, jadi penjaga
    mata uang per-paket (29/09) tidak bisa melihatnya — tetapi halamannya
    sendiri menyebut "CAD".
    """
    return sorted(set(ISO_MATA_UANG.findall(text))
                  | set(AWALAN_MATA_UANG.findall(text)))


# Ambang "isi tak terbaca". Diukur 04/12/2026 ke SELURUH arsip mentah (2384
# berkas): 19 berkas grafana yang rusak berisi 42% karakter pengganti U+FFFD;
# halaman normal paling tinggi 0,004% (weaviate, 1 karakter). Jaraknya
# ribuan kali lipat, jadi 5% + minimal 100 karakter tidak akan mengenai
# halaman yang sehat.
BATAS_RASIO_TAK_TERBACA = 0.05
BATAS_JUMLAH_TAK_TERBACA = 100


def isi_tak_terbaca(raw_html: str) -> bool:
    """Server menjawab 200, tetapi isinya byte terkompresi, bukan HTML.

    29/09 s/d 02/12/2026: grafana.com 19 kali mengirim isi terkompresi yang
    tidak terurai (penyebab pastinya belum diketahui — run.py kini mencatat
    Content-Encoding-nya). httpx membacanya sebagai teks, setiap byte yang
    bukan UTF-8 menjadi U+FFFD, dan halamannya tetap berstatus "ok" dengan 0
    paket. Akibatnya setiap kali: 20 paket "hilang" hari itu, 20 paket
    "muncul" lagi besoknya, dan satu berkas sampah masuk arsip mentah.
    """
    if not raw_html:
        return False
    n = raw_html.count("�")
    return (n >= BATAS_JUMLAH_TAK_TERBACA
            and n / len(raw_html) > BATAS_RASIO_TAK_TERBACA)


def process(raw_html: str) -> dict:
    soup, archive_html = clean_html(raw_html)
    text = to_text(soup)
    return {
        "currency_hints": petunjuk_mata_uang(text),
        "soup": soup,
        "archive_html": archive_html,
        "text": text,
        "content_hash": sha256(text),
        "raw_hash": sha256(raw_html),
        "text_bytes": len(text.encode("utf-8")),
    }
