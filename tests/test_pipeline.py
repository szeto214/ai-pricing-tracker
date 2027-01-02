"""Uji pipeline tanpa menyentuh internet.

    python -m tests.test_pipeline

Yang diuji:
  1. Stabilitas hash  — nonce/uuid/timestamp yang berubah tiap muat TIDAK boleh
     menghasilkan perubahan. Ini syarat hidup-mati arsip.
  2. Ekstraksi        — kartu paket, JSON-LD, dan tabel harga API.
  3. Diff             — kenaikan harga, paket baru, paket hilang, fitur berubah.
  4. robots.txt       — halaman yang dilarang benar-benar dilewati.
  5. End-to-end       — kolektor jalan dua kali terhadap server lokal:
                        run 1 = first_seen, run 2 = tidak ada perubahan,
                        run 3 setelah harga diubah = price_change tercatat.
"""

from __future__ import annotations

import datetime as dt
import http.server
import json
import os
import shutil
import socketserver
import sys
import tempfile
import threading
import uuid
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="apt-test-"))
os.environ["APT_DATA_DIR"] = str(_TMP / "data")
os.environ["APT_MIN_INTERVAL"] = "0"

from collector import config, extract, normalize, storage  # noqa: E402
from collector.diff import compare, diff_plans  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    if condition:
        print(f"  ok   {label}")
    else:
        print(f"  GAGAL {label} {detail}")
        FAILURES.append(f"{label} {detail}")


def render(name: str, **subs: str) -> str:
    html = (TESTS / "fixtures" / name).read_text(encoding="utf-8")
    defaults = {
        "__NONCE__": uuid.uuid4().hex,
        "__BUILD__": uuid.uuid4().hex[:12],
        "__UUID__": str(uuid.uuid4()),
        "__TS__": "2026-08-27T09:14:03Z",
    }
    defaults.update(subs)
    for k, v in defaults.items():
        html = html.replace(k, v)
    return html


# --------------------------------------------------------------------------- #
def test_hash_stability() -> None:
    print("\n1. stabilitas hash terhadap noise")
    for fixture in ("cards.html", "jsonld.html", "apitable.html"):
        a = normalize.process(render(fixture))
        b = normalize.process(render(fixture))
        check(f"{fixture}: hash sama meski nonce/uuid berbeda",
              a["content_hash"] == b["content_hash"],
              f"\n       {a['content_hash'][:16]} vs {b['content_hash'][:16]}")
        check(f"{fixture}: hash mentah memang berbeda (noise nyata ada)",
              a["raw_hash"] != b["raw_hash"])

    changed = normalize.process(render("cards.html").replace("$20", "$25"))
    base = normalize.process(render("cards.html"))
    check("perubahan harga sungguhan mengubah hash",
          changed["content_hash"] != base["content_hash"])

    text = base["text"]
    check("banner cookie dibuang dari teks", "Accept all cookies" not in text)
    check("isi utama tetap ada", "Unlimited completions" in text)
    check("teks tidak mengandung kode JS", "window.__BUILD__" not in text)


def test_nested_noise() -> None:
    """Regresi: wadah bising bersarang pernah menjatuhkan 7 target sekaligus.

    Saat sebuah induk di-decompose, bs4 ikut menghancurkan seluruh
    keturunannya dan `tag.attrs` jadi None. Kode lama masih menyentuh tag
    mati itu -> AttributeError -> target gagal total, padahal halamannya
    baik-baik saja.
    """
    print("\n1b. wadah bising bersarang (regresi crash)")
    html = render("nested-noise.html")
    try:
        proc = normalize.process(html)
        crashed = None
    except Exception as exc:  # noqa: BLE001
        proc, crashed = None, f"{type(exc).__name__}: {exc}"
    check("normalisasi tidak crash", crashed is None, f"-> {crashed}")
    if proc is None:
        return

    check("banner consent bersarang terbuang",
          "We value your privacy" not in proc["text"])
    check("widget chat terbuang", "chat" not in proc["text"].lower())
    check("isi harga selamat",
          "Unlimited projects" in proc["text"] and "$49" in proc["text"])

    res = extract.extract("noisy", proc["soup"], html)
    names = sorted(p["name"] for p in res["plans"])
    check("2 paket tetap terekstrak", names == ["Growth", "Starter"], f"-> {names}")

    a = normalize.process(render("nested-noise.html"))
    check("hash tetap stabil", a["content_hash"] == proc["content_hash"])


def test_site_chrome_noise() -> None:
    """Regresi dari snapshot kedua (28/08/2026).

    15 dari 65 halaman tercatat "berubah" padahal harganya diam. Yang bergerak:
    penghitung bintang (firecrawl 173.1K -> 173.4K) dan label menu footer
    (mistral "Legal" -> "Company"). Kalau dibiarkan, firecrawl akan melapor
    berubah SETIAP HARI selamanya dan arsipnya jadi tidak bisa dipercaya.
    """
    print("\n2b. perabot situs & penghitung (regresi derau harian)")

    a = normalize.process(render("chrome-noise.html",
                                __STARS__="173.1K", __FOOTER_LABEL__="Legal"))
    b = normalize.process(render("chrome-noise.html",
                                __STARS__="173.4K", __FOOTER_LABEL__="Company"))

    check("penghitung berubah + label footer berubah -> TIDAK dianggap berubah",
          a["content_hash"] == b["content_hash"],
          f"\n       {a['content_hash'][:16]} vs {b['content_hash'][:16]}")
    check("penghitung tidak tersisa di teks", "173.1K" not in a["text"])
    check("menu navigasi terbuang", "Docs" not in a["text"])
    check("label footer terbuang", "Careers" not in a["text"])

    # Yang penting: batas kuota BUKAN penghitung, dan harus tetap terbaca.
    check("batas kuota tetap utuh", "10K requests per month" in a["text"],
          f"-> {a['text']!r}")
    check("isi harga tetap utuh",
          "$16" in a["text"] and "500 credits per month" in a["text"])

    # Perubahan kuota sungguhan tetap harus terdeteksi.
    c = normalize.process(
        render("chrome-noise.html", __STARS__="173.1K", __FOOTER_LABEL__="Legal")
        .replace("10K requests per month", "5K requests per month"))
    check("penurunan kuota 10K -> 5K tetap terdeteksi",
          c["content_hash"] != a["content_hash"])

    res = extract.extract("noise", a["soup"], render("chrome-noise.html"))
    names = sorted(p["name"] for p in res["plans"])
    check("2 paket tetap terekstrak", names == ["Free", "Standard"], f"-> {names}")


def test_extraction() -> None:
    print("\n2. ekstraksi")
    html = render("cards.html")
    proc = normalize.process(html)
    res = extract.extract("acme", proc["soup"], html)
    names = [p["name"] for p in res["plans"]]
    check("kartu: 3 paket terdeteksi", len(res["plans"]) == 3, f"-> {names}")
    check("kartu: nama paket benar",
          {"Hobby", "Pro", "Business"} <= set(names), f"-> {names}")
    by_name = {p["name"]: p for p in res["plans"]}
    if "Pro" in by_name:
        check("kartu: harga Pro = 20 USD/month",
              by_name["Pro"]["amount"] == 20.0
              and by_name["Pro"]["currency"] == "USD"
              and by_name["Pro"]["period"] == "month",
              f"-> {by_name['Pro']}")
        check("kartu: fitur Pro terambil",
              "Unlimited completions" in by_name["Pro"]["features"])
    if "Hobby" in by_name:
        check("kartu: paket gratis terdeteksi sebagai 0",
              by_name["Hobby"]["amount"] == 0.0, f"-> {by_name['Hobby']}")

    html = render("jsonld.html")
    proc = normalize.process(html)
    res = extract.extract("bolt", proc["soup"], html)
    check("jsonld: dipakai sebagai sumber", res["extractor"] == "jsonld",
          f"-> {res['extractor']}")
    amounts = sorted(p["amount"] for p in res["plans"])
    check("jsonld: 3 harga benar", amounts == [0.0, 29.0, 199.0], f"-> {amounts}")

    html = render("apitable.html")
    proc = normalize.process(html)
    res = extract.extract("nimbus", proc["soup"], html)
    check("tabel API: 1 tabel terambil", len(res["tables"]) == 1,
          f"-> {len(res['tables'])}")
    if res["tables"]:
        rows = res["tables"][0]["rows"]
        check("tabel API: 4 baris (header + 3 model)", len(rows) == 4, f"-> {rows}")
        check("tabel API: caption terbaca",
              res["tables"][0]["caption"] == "Text models")


def test_secret_redaction() -> None:
    """Regresi: satu contoh kredensial di halaman harga menolak SELURUH commit.

    Push protection GitHub menolak push #1 gara-gara contoh password PlanetScale
    di halaman harga mereka. 64 halaman lain ikut gagal tersimpan.
    """
    print("\n3b. penyamaran token berbentuk kredensial")

    # JANGAN menyatukan potongan-potongan ini menjadi satu literal.
    # Semuanya token palsu, tapi push protection GitHub memindai isi berkas
    # dan menolak push kalau polanya utuh — versi pertama berkas ini benar-benar
    # ditolak karena kunci Stripe dan Slack palsu di sini. Dipecah supaya
    # berkasnya sendiri tidak pernah cocok dengan pola apa pun.
    samples = [
        ("PlanetScale", ["mysql://user:pscale_", "pw_aBcD1234EfGh5678IjKl9012@h"]),
        ("OpenAI", ["Authorization: Bearer sk", "-proj1234567890ABCDEFGHIJKLMNOP"]),
        ("Anthropic", ["x-api-key: sk-ant", "-api03-AbCdEfGh1234567890IjKlMnOp"]),
        ("GitHub PAT", ["token ghp", "_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"]),
        ("AWS", ["AKIA", "IOSFODNN7EXAMPLE"]),
        ("Stripe", ["sk_", "live_51ABCDEFGHIJKLMNOPQRSTUVWX"]),
        ("Slack", ["xoxb", "-123456789012-abcdefghijklmnop"]),
        ("JWT", ["eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0", "NTY3ODkw.dBjftJeZ4CVPmB92K"]),
        ("generik", ["acme_", "token_QWERTYUIOPASDFGHJKL123"]),
    ]
    for label, parts in samples:
        raw = "".join(parts)
        html = f"<html><body><p>{raw}</p><p>Pro $20/month</p></body></html>"
        text = normalize.to_text(normalize.clean_html(html)[0])
        leaked = [tok for tok in raw.replace(":", " ").replace("/", " ").split()
                  if len(tok) > 24 and tok in text]
        check(f"{label} disamarkan", not leaked, f"-> bocor: {leaked}")

    # Harga di halaman yang sama tidak boleh ikut hilang.
    token = "pscale_" + "pw_aBcD1234EfGh5678IjKl9012"
    html = (f"<html><body><p>{token}</p>"
            "<p>Scaler Pro $39/month</p></body></html>")
    text = normalize.to_text(normalize.clean_html(html)[0])
    check("harga di halaman yang sama tetap utuh", "$39" in text, f"-> {text!r}")


def test_plan_name_sanity() -> None:
    """Regresi dari snapshot ketiga (29/08/2026).

    Ringkasan melaporkan "Perubahan harga: 4", padahal keempatnya palsu:
    judul bagian ("Everything in Pro and:"), nama model ("Kimi K2.7 Code"),
    dan bahkan angka harga ("$4.00") terbaca sebagai NAMA PAKET, lalu
    penambahan/penghapusannya dihitung sebagai perubahan harga. Metrik itu
    yang menentukan gerbang bulan ke-3 — kalau menggelembung, gerbangnya
    kehilangan arti.
    """
    print("\n3c. saringan nama paket")
    from collector.extract import _plausible_plan_name as ok

    for bad in ["Everything in Pro and:", "Everything in Free and", "$4.00",
                "1.234", "Includes everything in Team:", "", "x",
                "Get started free", "Contact sales",
                # Kasus nyata dari snapshot 01/09/2026:
                "How much does SonarQube cost?",   # pertanyaan FAQ (sonarsource)
                "Pricing",                          # judul halaman (redis)
                "Let's talk numbers",               # ajakan bicara (redis)
                "Plans", "Compare plans", "FAQ", "Contact us",
                "Images with fewer than 50,000 px",  # kalimat dokumentasi
                # Kasus nyata dari snapshot 02/09/2026:
                "Up to 15% off",      # badge promo (replit)
                "Save 20%",           # badge promo
                "by",                 # pecahan kalimat (openrouter)
                "and", "per",
                ]:
        check(f"tolak nama palsu: {bad!r}", not ok(bad))
    for good in ["Pro", "Business", "Free", "Team", "Scale", "Enterprise",
                 "Pay as you go", "Hobby",
                 # Nama sah dari data nyata — tidak boleh ikut tersaring:
                 "Essentials", "Cloud Coding Agent", "Serverless Training API",
                 "RTX PRO 6000 Max-Q", "H100 PCIE", "Pricing Pro"]:
        check(f"terima nama sah: {good!r}", ok(good))

    # Sampah di kedua sisi tidak boleh menghasilkan peristiwa apa pun.
    old = [{"name": "Pro", "amount": 20.0, "period": "month", "features": []},
           {"name": "Everything in Pro and:", "amount": 0.0, "features": []}]
    new = [{"name": "Pro", "amount": 20.0, "period": "month", "features": []}]
    check("sampah hilang dari rekaman -> nol peristiwa",
          diff_plans(old, new) == [], f"-> {diff_plans(old, new)}")

    # Penghapusan paket SUNGGUHAN tetap harus tercatat.
    real = diff_plans(
        [{"name": "Free", "amount": 0.0, "features": []},
         {"name": "Pro", "amount": 20.0, "features": []}],
        [{"name": "Pro", "amount": 20.0, "features": []}])
    check("penghapusan paket sungguhan tetap tercatat",
          any(e["type"] == "plan_removed" and e["plan"] == "Free" for e in real),
          f"-> {real}")

    # Tanda baca menggantung tidak boleh menghasilkan paket hilang + baru.
    from collector.extract import clean_plan_name
    check("nama dirapikan: 'Single Sign-On -' -> 'Single Sign-On'",
          clean_plan_name("Single Sign-On -") == "Single Sign-On")
    same = diff_plans(
        [{"name": "Single Sign-On", "amount": 150.0, "features": []}],
        [{"name": "Single Sign-On", "amount": 150.0, "features": []}])
    check("nama identik -> nol peristiwa", same == [], f"-> {same}")


def test_phantom_free() -> None:
    """"Harga tidak ditemukan" bukan "harganya nol".

    Halaman Mailchimp menghitung harganya di sisi klien, jadi sebagian
    pengambilan menghasilkan HTML tanpa angka sama sekali. Satu elemen "Free"
    yang nyasar di tabel fitur lalu membuat seluruh paket terbaca gratis, dan
    keesokan harinya tercatat sebagai penurunan harga 100%. Selama sepekan itu
    mengisi separuh metrik gerbang dengan peristiwa yang tidak pernah terjadi.
    """
    print("\n7. harga hilang bukan berarti gratis")
    html = """<!doctype html><html><body>
      <div><h3>Hobby</h3><p>Free</p><ul><li>1 project</li></ul></div>
      <div><h3>Standard</h3>
        <p>Send up to 6,000 emails each month. Need to manage more contacts?
           Get in touch to learn about custom plans.</p>
        <table><tr><td>Automations</td><td>Free</td></tr>
               <tr><td>Support</td><td>Email</td></tr></table>
      </div>
      <div><h3>Pro</h3><p>$20<span>/month</span></p><ul><li>Everything</li></ul></div>
    </body></html>"""
    res = extract.extract("acme", normalize.process(html)["soup"], html)
    by = {p["name"]: p for p in res["plans"]}
    check("kartu tanpa harga TIDAK ditebak sebagai Free",
          "Standard" not in by, f"-> {sorted(by)}")
    check("paket gratis sungguhan tetap terbaca",
          by.get("Hobby", {}).get("amount") == 0.0, f"-> {by.get('Hobby')}")
    check("paket berharga tidak terpengaruh",
          by.get("Pro", {}).get("amount") == 20.0, f"-> {by.get('Pro')}")
    check("penanda gratis di slot harga diterima",
          extract._free_in_price_slot("Hobby Free 1 project"))
    check("penanda gratis terkubur di tabel fitur ditolak",
          not extract._free_in_price_slot(
              "Standard Send up to 6,000 emails each month. Need to manage "
              "more contacts? Get in touch to learn about custom plans. "
              "Automations Free"))


def test_jsonld_only_pages() -> None:
    """Halaman yang isinya cuma cangkang SPA + JSON-LD.

    Ditemukan 05/09/2026. Arsip jira seluruhnya berbunyi
    `<div id="wac-root"></div>` — teksnya kosong, jadi content_hash-nya sama
    persis dengan bitwarden, confluence dan n8n: hash string kosong. Selama itu
    harga jira yang tercatat ($7.91 Standard, $14.54 Premium) datang dari
    JSON-LD, yang dibuang sebelum pengarsipan. Dua akibatnya:
    perubahan harga di sana tidak akan pernah terdeteksi, dan angka yang
    terlanjur dicatat tidak bisa diperiksa ulang dari arsip.
    """
    print("\n8. halaman JSON-LD tanpa teks")
    html = ('<!doctype html><html><head><script type="application/ld+json">'
            '{"@type":"Product","offers":[{"@type":"Offer","name":"Standard",'
            '"price":"7.91","priceCurrency":"USD"}]}</script>'
            '<script>var k="pscale_pw_' + "a" * 32 + '";</script>'
            '</head><body><div id="wac-root"></div></body></html>')
    proc = normalize.process(html)
    check("teks tetap kosong (JSON-LD tidak mencemari teks/hash)",
          proc["text"].strip() == "", f"-> {proc['text']!r}")
    check("halaman ditandai tipis",
          proc["text_bytes"] < config.THIN_TEXT_BYTES, f"-> {proc['text_bytes']}")
    check("JSON-LD ikut tersimpan di arsip",
          "ld+json" in proc["archive_html"] and "7.91" in proc["archive_html"])
    check("script biasa TETAP tidak diarsipkan",
          "var k=" not in proc["archive_html"])
    check("kredensial di dalam JSON-LD tetap disamarkan",
          "pscale_pw_" not in proc["archive_html"], )

    naik = normalize.process(html.replace('"7.91"', '"9.50"'))
    check("hash teks memang tidak bergerak — inilah titik butanya",
          naik["content_hash"] == proc["content_hash"])
    check("tapi arsipnya kini menyimpan bedanya",
          naik["archive_html"] != proc["archive_html"])

    # --- deteksi ------------------------------------------------------------
    base = {"content_hash": "sama", "text_bytes": 1, "_text": "",
            "plans": [{"name": "Standard", "amount": 7.91, "currency": "USD",
                       "period": "month"}], "models": []}
    tetap = dict(base, plans=[dict(base["plans"][0])])
    check("tipis + isi sama -> tetap tenang", compare(base, tetap, "") is None)

    beda = dict(base, plans=[dict(base["plans"][0], amount=9.5)])
    ch = compare(base, beda, "")
    check("tipis + harga JSON-LD bergerak -> terdeteksi",
          ch is not None and ch["kind"] == "price_change",
          f"-> {ch and ch['kind']}")

    # 12/11/2026 — aturan ini DIUBAH, dengan pengukuran.
    #
    # Dulu: pada halaman normal (teks tebal), hash teks adalah SATU-SATUNYA
    # pemicu. Alasannya masuk akal pada masanya — ekstraksi masih goyah tiap
    # hari, dan memakai sidik jari terstruktur akan membuat arsip berisik.
    #
    # Lubangnya terbukti 05/11: Inngest menambahkan blok JSON-LD di dalam
    # <script> — yang tidak pernah jadi teks — sehingga hash teksnya SAMA
    # PERSIS dua hari berturut-turut, sementara paket yang tercatat jatuh dari
    # 10 menjadi 3. Tidak ada peristiwa, tidak ada arsip mentah hari itu.
    #
    # Diukur di SELURUH arsip (77 hari x ~134 halaman = 10.318 halaman-hari):
    # 222 kejadian "hash sama tapi isi terbaca berbeda", TAPI 216 di antaranya
    # terjadi sebelum 08/10 — masa ketika pembacanya sendiri berubah hampir
    # tiap hari (30/08: 38, 05/09: 117). Dalam 35 hari terakhir hanya **6**,
    # dan 4 di antaranya hari pemasangan kode kita sendiri. Jadi arsipnya
    # tetap tenang; yang berubah hanya: perubahan yang nyata tidak lagi hilang
    # tanpa jejak.
    tebal = dict(base, text_bytes=50_000)
    tebal_sama = dict(base, text_bytes=50_000, plans=[dict(base["plans"][0])])
    check("halaman normal yang benar-benar sama -> tetap tenang",
          compare(tebal, tebal_sama, "") is None)
    tebal_beda = dict(beda, text_bytes=50_000)
    ch = compare(tebal, tebal_beda, "")
    check("halaman normal: hash sama tapi ISI TERBACA berbeda -> tercatat",
          ch is not None, "-> perubahan hilang tanpa jejak (lubang 05/11)")

    # Sumber bacaan berpindah -> angkanya tidak sebanding.
    dom = dict(base, text_bytes=50_000, extractor="dom")
    jsonld = dict(beda, text_bytes=50_000, extractor="jsonld")
    ch = compare(dom, jsonld, "")
    jenis = [e["type"] for e in (ch or {}).get("plan_events", [])]
    check("pindah ekstraktor -> BUKAN perubahan harga",
          ch is not None and "price_changed" not in jenis
          and "extractor_changed" in jenis, f"-> {jenis}")
    sama_sumber = dict(beda, text_bytes=50_000, extractor="dom")
    jenis = [e["type"] for e in (compare(dom, sama_sumber, "") or {}).get("plan_events", [])]
    check("sumber sama -> perubahan harga tetap tercatat",
          "price_changed" in jenis, f"-> {jenis}")


def test_parser_version_guard() -> None:
    """Pembaca angka berubah != harga berubah.

    Terjadi 05/09/2026. PRICE_RE dilebarkan dari 2 ke 6 desimal — perbaikan
    yang benar — tapi rekaman kemarin sudah tersimpan dengan pembacaan lama.
    Keesokan harinya pembanding melihat $0.00 -> $0.0045 pada halaman yang
    sama persis dan mencatatnya sebagai kenaikan harga: 26 angka palsu di 7
    halaman, tanpa satu vendor pun mengubah harga.
    """
    print("\n9. penjaga versi pembaca")
    old = {
        "parser_version": 1, "content_hash": "a", "_text": "x",
        "plans": [{"name": "Pro", "price_raw": "$0.00", "amount": 0.0,
                   "currency": "USD", "period": "month"}],
        "models": [],
    }
    new = {
        "parser_version": 2, "content_hash": "b",
        "plans": [{"name": "Pro", "price_raw": "$0.0045", "amount": 0.0045,
                   "currency": "USD", "period": "month"}],
        "models": [],
    }
    ch = compare(old, new, "y")
    check("versi pembaca beda -> BUKAN price_change",
          ch["kind"] == "parser_upgrade", f"-> {ch['kind']}")
    check("peristiwanya tetap tercatat, tidak ada yang hilang",
          any(e["type"] == "price_changed" for e in ch["plan_events"]),
          f"-> {ch['plan_events']}")
    check("versi asal & tujuan ikut dicatat",
          ch["parser_version_from"] == 1 and ch["parser_version_to"] == 2)

    same = dict(new, parser_version=1)
    check("versi pembaca sama -> perubahan harga dihitung seperti biasa",
          compare(old, same, "y")["kind"] == "price_change")

    # Rekaman lama (sebelum penanda ini ada) tidak boleh membungkam sinyal asli
    # selama sehari tanpa alasan — kasusnya sudah ditangani lewat corrections.
    tanpa_versi = {k: v for k, v in old.items() if k != "parser_version"}
    check("rekaman tanpa penanda dianggap versi sekarang",
          compare(tanpa_versi, dict(new, parser_version=config.PARSER_VERSION),
                  "y")["kind"] == "price_change")


def test_corrections_log() -> None:
    """Arsip tidak ditulis ulang; penghitungnya yang menyesuaikan."""
    print("\n10. catatan koreksi")
    path = config.CHANGES_DIR / "corrections.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"date": "2026-09-05", "slug": "voyage-ai",
                    "kind": "price_change", "reason": "uji"}) + "\n"
        + "\n"                                   # baris kosong harus diabaikan
        + "{bukan json}\n",                      # baris rusak tidak boleh crash
        encoding="utf-8")
    got = storage.load_corrections()
    check("koreksi terbaca sebagai (tanggal, slug, kind)",
          got == {("2026-09-05", "voyage-ai", "price_change")}, f"-> {got}")
    path.unlink()
    check("tanpa berkas koreksi: kosong, bukan galat",
          storage.load_corrections() == set())


def test_model_tables() -> None:
    """Harga per-model dari tabel halaman API.

    Sampai 04/09/2026 perubahan di halaman harga API selalu jatuh ke
    `catalog_change`, karena nama model terbaca sebagai nama paket:
    `gpt-6-astra` tercatat sebagai "paket baru". Padahal itu peristiwa harga
    yang sah — dan halaman-halaman inilah yang paling sering berubah.
    """
    print("\n6. tabel harga model")
    from collector.modeltable import diff_models

    html = render("modeltable.html")
    proc = normalize.process(html)
    res = extract.extract("zephyr", proc["soup"], html)
    models = {m["model"]: m for m in res["models"]}

    check("model terbaca dari tabel", set(models) ==
          {"zephyr-large", "zephyr-mini", "zephyr-embed", "zephyr-embed-lite"},
          f"-> {sorted(models)}")
    check("tabel perbandingan paket TIDAK dibaca sebagai model",
          not any(m in models for m in ("Seats", "Support")))
    # Kolom pertamanya berjudul "MODEL", jadi pemeriksaan header saja tidak
    # cukup — yang menolaknya adalah bentuk: cuma 2 dari 6 baris berisi harga.
    check("tabel yang diputar (model jadi kolom) TIDAK dibaca sebagai model",
          not any(m in models for m in
                  ("1M INPUT TOKENS", "1M OUTPUT TOKENS", "CONTEXT LENGTH")),
          f"-> {sorted(models)}")

    if "zephyr-large" in models:
        p = models["zephyr-large"]["prices"]
        check("kolom berjudul sama diberi nomor, tidak saling menimpa",
              p.get("input", {}).get("amount") == 10.0
              and p.get("input (2)", {}).get("amount") == 20.0
              and p.get("output (2)", {}).get("amount") == 75.0, f"-> {p}")
    if "zephyr-embed" in models:
        check("enam desimal utuh ($0.00012, bukan $0.00)",
              models["zephyr-embed"]["prices"]["price per thousand tokens"]["amount"]
              == 0.00012, f"-> {models['zephyr-embed']['prices']}")
        check("satuan harga terbaca dari caption",
              "thousand tokens" in models["zephyr-embed"]["unit"],
              f"-> {models['zephyr-embed']['unit']}")

    check("tabel yang dicetak dua kali tidak menggandakan model",
          len([m for m in res["models"] if m["model"] == "zephyr-large"]) == 1)

    # --- pembanding --------------------------------------------------------
    old = res["models"]
    naik = json.loads(json.dumps(old))
    for m in naik:
        if m["model"] == "zephyr-mini":
            m["prices"]["input"] = {"raw": "$0.30", "amount": 0.30}
    ev = diff_models(old, naik)
    check("kenaikan harga model terdeteksi sekali",
          len(ev) == 1 and ev[0]["type"] == "model_price_changed"
          and ev[0]["model"] == "zephyr-mini", f"-> {ev}")
    if ev and ev[0].get("changes"):
        c = ev[0]["changes"][0]
        check("persentase & arah benar (0.20 -> 0.30 = +50%)",
              c["pct_change"] == 50.0 and c["direction"] == "up", f"-> {c}")

    tambah = json.loads(json.dumps(old))
    tambah.append({"key": "zephyr-ultra", "model": "zephyr-ultra",
                   "prices": {"input": {"raw": "$30", "amount": 30.0}},
                   "currency": "USD", "unit": ""})
    types = {e["type"] for e in diff_models(old, tambah)}
    check("model baru tercatat sebagai model_added", types == {"model_added"},
          f"-> {types}")
    check("model hilang tercatat sebagai model_removed",
          {e["type"] for e in diff_models(tambah, old)} == {"model_removed"})
    check("halaman tanpa perubahan: tidak ada peristiwa",
          diff_models(old, json.loads(json.dumps(old))) == [])

    # Ini yang mencegah banjir laporan di hari pertama pemasangan: rekaman
    # kemarin belum punya kunci "models" sama sekali, jadi seluruh isi tabel
    # akan terbaca sebagai "model baru" kalau tidak dijaga.
    check("rekaman lama tanpa tabel model: DIAM, bukan banjir model baru",
          diff_models(None, old) == [], f"-> {len(diff_models(None, old))}")

    # --- klasifikasi --------------------------------------------------------
    base = {"content_hash": "a", "plans": [], "models": old, "_text": "x"}
    moved = {"content_hash": "b", "plans": [], "models": naik}
    ch = compare(base, moved, "y")
    check("harga model bergerak -> price_change", ch["kind"] == "price_change",
          f"-> {ch['kind']}")
    added = {"content_hash": "b", "plans": [], "models": tambah}
    ch2 = compare(base, added, "y")
    check("model baru saja -> catalog_change", ch2["kind"] == "catalog_change",
          f"-> {ch2['kind']}")
    lama = {"content_hash": "a2", "plans": [], "_text": "x"}   # tanpa "models"
    ch3 = compare(lama, moved, "y")
    check("hari pertama: bukan price_change palsu",
          ch3["kind"] == "page_change" and ch3["model_events"] == [],
          f"-> {ch3['kind']}")


def test_model_table_shapes() -> None:
    """Bentuk tabel harga lain yang ditemukan di arsip 06/09/2026."""
    print("\n6b. bentuk tabel harga lain")
    from collector.modeltable import _is_model_column

    check("kolom 'Base Model' dikenali", _is_model_column("base model"))
    check("kolom 'GPU Type' dikenali", _is_model_column("gpu type"))
    check("kolom 'Hardware' dikenali", _is_model_column("hardware"))
    check("kolom 'Base model parameter count' dikenali",
          _is_model_column("base model parameter count"))
    check("kolom 'Feature' DITOLAK — itu tabel perbandingan paket",
          not _is_model_column("feature"))
    check("kolom 'Model capabilities' DITOLAK",
          not _is_model_column("model capabilities"))
    check("kalimat panjang ditolak",
          not _is_model_column("compare every model across all of our plans"))

    # --- tabel tanpa baris judul (bentuk together-ai) -----------------------
    tanpa_judul = """<!doctype html><html><body><table>
      <tr><td>MiniMax M3</td><td>$0.30</td><td>$1.20</td></tr>
      <tr><td>Kimi K3</td><td>$3.00</td><td>$15.00</td></tr>
      <tr><td>Qwen3 Plus</td><td>$0.80</td><td>$2.40</td></tr>
    </table></body></html>"""
    res = extract.extract("t", normalize.process(tanpa_judul)["soup"], tanpa_judul)
    got = {m["model"] for m in res["models"]}
    check("tabel tanpa judul kolom tetap terbaca",
          got == {"MiniMax M3", "Kimi K3", "Qwen3 Plus"}, f"-> {sorted(got)}")
    check("jumlah kolom ikut ke dalam kunci",
          all(m["key"].endswith("|k3") for m in res["models"]),
          f"-> {[m['key'] for m in res['models']]}")

    # --- nama baris berulang antar tabel (bentuk halaman Gemini) -----------
    # Satu tabel per model, semua memakai baris "Input price"/"Output price".
    # Dengan kolom bernomor posisi, baris milik model berbeda bertabrakan pada
    # kunci yang sama — dan satu model baru akan menggeser SEMUA kunci lalu
    # tercatat sebagai harga bergerak. Harus ditolak seluruhnya.
    bertabrakan = """<!doctype html><html><body>
      <h3>gemini-flash</h3><table>
        <tr><td>Input price</td><td>Free of charge</td><td>$0.375</td></tr>
        <tr><td>Output price</td><td>Free of charge</td><td>$1.875</td></tr>
        <tr><td>Context caching price</td><td>Free of charge</td><td>$0.0375</td></tr>
      </table>
      <h3>gemini-pro</h3><table>
        <tr><td>Input price</td><td>Not available</td><td>$1.35</td></tr>
        <tr><td>Output price</td><td>Not available</td><td>$6.75</td></tr>
        <tr><td>Context caching price</td><td>Not available</td><td>$0.135</td></tr>
      </table>
    </body></html>"""
    res2 = extract.extract("g", normalize.process(bertabrakan)["soup"], bertabrakan)
    check("nama baris berulang antar tabel -> ditolak seluruhnya",
          res2["models"] == [], f"-> {[m['model'] for m in res2['models']]}")


def test_price_moves_need_a_moving_number() -> None:
    """Mata uang berubah tapi angkanya sama = BUKAN perubahan harga.

    07/09/2026: halaman Confluence mulai dirender JavaScript, ekstraktornya
    berpindah dari JSON-LD ke DOM, dan paket "Free" terbaca `0 (USD)` kemarin
    lalu `Free (mata uang tidak diketahui)` hari ini. Nol tetap nol — tapi
    tercatat sebagai perubahan harga. Dari 123 catatan price_changed di arsip,
    hanya inilah satu-satunya yang angkanya tidak bergerak.
    """
    print("\n6e. harga bergerak = angkanya berubah")
    sama = diff_plans(
        [{"name": "Free", "price_raw": "0", "amount": 0.0, "currency": "USD"}],
        [{"name": "Free", "price_raw": "Free", "amount": 0.0, "currency": None}])
    check("mata uang jadi tidak diketahui -> bukan peristiwa apa pun",
          sama == [], f"-> {sama}")

    pindah = diff_plans(
        [{"name": "Pro", "price_raw": "$20", "amount": 20.0, "currency": "USD"}],
        [{"name": "Pro", "price_raw": "€20", "amount": 20.0, "currency": "EUR"}])
    check("USD -> EUR dengan angka sama -> currency_changed, bukan harga",
          [e["type"] for e in pindah] == ["currency_changed"], f"-> {pindah}")

    naik = diff_plans(
        [{"name": "Pro", "price_raw": "$20", "amount": 20.0, "currency": "USD"}],
        [{"name": "Pro", "price_raw": "$25", "amount": 25.0, "currency": "USD"}])
    check("angka bergerak -> tetap price_changed",
          [e["type"] for e in naik] == ["price_changed"], f"-> {naik}")


def test_free_name_contradiction() -> None:
    """Namanya bilang gratis, angkanya bilang berbayar — kartunya salah baca.

    Ditemukan 07/09 lewat Mailchimp: "Free for 14 days" kemarin Free, hari ini
    $20. Sapuan seluruh arsip menemukan 13 kartu serupa di 8 situs — airtable
    "Free" $20, github-copilot "Free plan" $15, newrelic "Free" $49 — semuanya
    salah, dan tiap satunya bom waktu yang sama.
    """
    print("\n6f. nama gratis vs angka berbayar")
    html = """<!doctype html><html><body>
      <div><h3>Free</h3><p>$0</p><ul><li>1 project</li></ul></div>
      <div><h3>Free for 14 days</h3><p>$20<span>/month</span></p>
           <ul><li>Trial banner</li></ul></div>
      <div><h3>Freelancer</h3><p>$12<span>/month</span></p>
           <ul><li>Paket sah, bukan pernyataan gratis</li></ul></div>
      <div><h3>Pro</h3><p>$20<span>/month</span></p><ul><li>Semua</li></ul></div>
    </body></html>"""
    res = extract.extract("acme", normalize.process(html)["soup"], html)
    by = {p["name"]: p for p in res["plans"]}
    check("kartu 'Free for 14 days' seharga $20 dibuang",
          "Free for 14 days" not in by, f"-> {sorted(by)}")
    check("paket gratis sungguhan tetap ada",
          by.get("Free", {}).get("amount") == 0.0, f"-> {by.get('Free')}")
    check("'Freelancer' TIDAK ikut terbuang — batas kata dijaga",
          by.get("Freelancer", {}).get("amount") == 12.0,
          f"-> {by.get('Freelancer')}")
    check("paket berbayar biasa tidak terpengaruh",
          by.get("Pro", {}).get("amount") == 20.0)


def test_settle_ms() -> None:
    """Jeda render per-target — untuk halaman yang lambat memunculkan harga.

    Empat target (bitwarden, n8n, loom, groq) sudah memakai render: js tapi
    arsipnya tetap cangkang kosong. Menaikkan jeda global akan memperlambat
    139 target lain tanpa alasan, jadi jedanya diberikan per target.

    Buktinya diambil lewat pengambilan harian yang normal — BUKAN lewat
    permintaan tambahan. Menjalankan validator pada hari yang sama dengan
    kolektor tetap berarti dua permintaan untuk satu halaman.
    """
    print("\n6d. jeda render per-target")
    from collector.fetcher import _settle

    check("tanpa setelan -> pakai bawaan",
          _settle(None) == config.JS_SETTLE_MS, f"-> {_settle(None)}")
    check("setelan wajar dipakai apa adanya", _settle(9000) == 9000)
    check("lebih kecil dari bawaan tidak menurunkan mutu",
          _settle(100) == config.JS_SETTLE_MS, f"-> {_settle(100)}")
    check("salah ketik tidak bisa menggantung eksekusi harian",
          _settle(9_999_999) == config.JS_SETTLE_MAX,
          f"-> {_settle(9_999_999)}")
    check("nol dianggap tidak diisi", _settle(0) == config.JS_SETTLE_MS)

    live = {t.slug: t for t in config.load_targets(ROOT / "targets" / "targets.yaml")}
    salah = [t.slug for t in live.values()
             if t.settle_ms and t.render != "js"]
    check("settle_ms tidak dipasang pada target static (tidak ada gunanya)",
          not salah, f"-> {salah}")


def test_heading_tail() -> None:
    """Nama yang BERAKHIR "pricing" adalah judul bagian, bukan produk.

    Sapuan arsip 10/09/2026 menemukan 20 baris seperti ini di 12 situs —
    "On-Demand GPU Pricing" $3.99, "Usage-based pricing" $50 — tidak satu pun
    benar-benar paket. Menariknya, setelah judulnya ditolak, nama produk yang
    sesungguhnya justru terbaca: hyperstack jadi "On-Demand GPU", pinecone
    jadi "multilingual-e5-large".
    """
    print("\n6g. judul bagian berakhiran 'pricing'")
    from collector.extract import _plausible_plan_name

    for buruk in ("On-Demand GPU Pricing", "Usage pricing", "Bunny Pricing",
                  "Standard pricing", "Pay as You Go Pricing"):
        check(f"{buruk!r} ditolak", not _plausible_plan_name(buruk))
    for baik in ("Pricing Pro", "Pro", "Team", "Enterprise", "GPU+"):
        check(f"{baik!r} tetap diterima", _plausible_plan_name(baik),
              f"-> ditolak")


def test_site_builder() -> None:
    """Halaman publik: aman, jujur, dan deterministik."""
    print("\n11. pembangun halaman publik")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site

    # --- keamanan: isi halaman berasal dari situs luar -----------------------
    jahat = '<script>alert(1)</script>'
    out = build_site.esc(jahat)
    check("teks dari situs luar di-escape, tidak bisa menyuntik skrip",
          "<script>" not in out and "&lt;script&gt;" in out, f"-> {out}")
    check("tanda kutip ikut di-escape (aman di dalam atribut)",
          "&quot;" in build_site.esc('a"b'))
    check("None tidak meledak", build_site.esc(None) == "")

    # --- label kolom sementara tidak ditampilkan mentah ----------------------
    ringkas = build_site._harga_ringkas({
        "kolom 2": {"raw": "$0.21"}, "kolom 3": {"raw": "$0.25"}})
    check("label 'kolom N' tidak muncul di halaman publik",
          ringkas == "$0.21 · $0.25", f"-> {ringkas!r}")
    ringkas2 = build_site._harga_ringkas({"input": {"raw": "$1.00"}})
    check("label sungguhan tetap ditampilkan",
          ringkas2 == "input: $1.00", f"-> {ringkas2!r}")

    # --- persentase ---------------------------------------------------------
    check("kenaikan diberi tanda +", "+12%" in build_site.fmt_pct(12))
    check("penurunan diberi kelas 'turun'", 'class="turun"' in
          build_site.fmt_pct(-5))
    check("persentase kosong tidak merusak", build_site.fmt_pct(None) == "")

    # --- peristiwa yang sudah dikoreksi tidak boleh tampil -------------------
    ubah = [{"date": "2026-09-07", "slug": "mailchimp", "name": "Mailchimp",
             "url": "https://x.test", "kind": "price_change",
             "plan_events": [{"type": "price_changed", "plan": "Free",
                              "from": {"raw": "Free"}, "to": {"raw": "$20"}}]}]
    tanpa = build_site.recent_rows(ubah, set(), "2026-09-07")
    dengan = build_site.recent_rows(
        ubah, {("2026-09-07", "mailchimp", "price_change")}, "2026-09-07")
    check("tanpa koreksi: baris tampil", len(tanpa) == 1, f"-> {tanpa}")
    check("sudah dikoreksi: TIDAK ditampilkan ke publik",
          dengan == [], f"-> {dengan}")


def test_target_diagnosis() -> None:
    """Validator harus memberi tindakan, bukan sekadar angka."""
    print("\n6c. diagnosis target")
    sys.path.insert(0, str(ROOT / "scripts"))
    from check_targets import diagnose

    tipis = {"thin": True, "plans": 0, "tables": 0}
    check("cangkang kosong pada target static -> sarankan render: js",
          "coba render: js" in diagnose(tipis, "static"))
    check("cangkang kosong PADAHAL sudah js -> sarankan tindakan lain",
          "kandidat nonaktif" in diagnose(tipis, "js"))
    check("halaman sehat -> tanpa catatan",
          diagnose({"thin": False, "plans": 4, "tables": 0}, "static") == "")
    check("hanya tabel -> wajar untuk halaman API",
          "wajar" in diagnose({"thin": False, "plans": 0, "tables": 3}, "static"))
    check("satu paket saja -> minta periksa manual",
          "periksa manual" in
          diagnose({"thin": False, "plans": 1, "tables": 0}, "static"))


def test_one_request_per_page() -> None:
    """Satu halaman = satu permintaan per eksekusi.

    Ditemukan 04/09/2026: `anthropic-claude` (…/pricing) dan `anthropic-api`
    (…/pricing#api) adalah halaman yang sama — fragment tidak pernah dikirim
    ke server. Penjaga sekali-per-hari memakai kunci slug, jadi keduanya lolos
    dan anthropic.com/pricing diambil dua kali sehari selama sepekan.
    """
    from collector.config import Target, fetch_key
    from collector.run import dedupe_by_url

    check("fragment diabaikan saat membandingkan halaman",
          fetch_key("https://a.com/pricing#api") == fetch_key("https://a.com/pricing"))
    check("garis miring di ujung diabaikan",
          fetch_key("https://a.com/pricing/") == fetch_key("https://a.com/pricing"))
    check("nama host tidak peka huruf besar-kecil",
          fetch_key("https://A.COM/pricing") == fetch_key("https://a.com/pricing"))
    check("query TIDAK diabaikan — halaman yang beda",
          fetch_key("https://a.com/p?plan=team") != fetch_key("https://a.com/p"))
    check("path akar tetap utuh",
          fetch_key("https://a.com/") == "https://a.com/")

    def t(slug, url):
        return Target(slug=slug, name=slug, url=url)

    kept, dropped = dedupe_by_url([
        t("anthropic-claude", "https://www.anthropic.com/pricing"),
        t("anthropic-api", "https://www.anthropic.com/pricing#api"),
        t("cursor", "https://cursor.com/pricing"),
    ])
    check("halaman ganda hanya diambil sekali",
          [x.slug for x in kept] == ["anthropic-claude", "cursor"],
          f"-> {[x.slug for x in kept]}")
    check("yang pertama di daftar dipertahankan",
          dropped == [("anthropic-claude", "anthropic-api")], f"-> {dropped}")

    import collector.config as _cfg
    live = [x for x in _cfg.load_targets(ROOT / "targets" / "targets.yaml")
            if x.enabled]
    _, live_dupes = dedupe_by_url(live)
    check("targets.yaml produksi tidak punya halaman ganda",
          live_dupes == [], f"-> {live_dupes}")


def test_change_classification() -> None:
    """`price_change` hanya untuk angka yang benar-benar bergerak.

    Snapshot 02/09/2026 menunjukkan penambahan/penghapusan paket tidak bisa
    dipercaya: halaman render-JS kadang menampilkan paket kadang tidak
    (synthesia "Free" hilang, suno "Free Plan" muncul), dan baris fitur ikut
    terbaca sebagai paket. Karena `price_change` adalah metrik penentu
    gerbang bulan ke-3, add/remove dipisah ke `catalog_change`.
    """
    print("\n3d. klasifikasi jenis perubahan")

    def kind_of(old_plans, new_plans):
        old = {"content_hash": "a", "plans": old_plans, "_text": "lama"}
        new = {"content_hash": "b", "plans": new_plans}
        return compare(old, new, "baru")["kind"]

    check("angka bergerak -> price_change",
          kind_of([{"name": "Pro", "amount": 20.0, "features": []}],
                  [{"name": "Pro", "amount": 25.0, "features": []}])
          == "price_change")

    check("paket baru muncul -> catalog_change (BUKAN price_change)",
          kind_of([{"name": "Pro", "amount": 20.0, "features": []}],
                  [{"name": "Pro", "amount": 20.0, "features": []},
                   {"name": "Max", "amount": 200.0, "features": []}])
          == "catalog_change")

    check("paket hilang -> catalog_change",
          kind_of([{"name": "Pro", "amount": 20.0, "features": []},
                   {"name": "Free", "amount": 0.0, "features": []}],
                  [{"name": "Pro", "amount": 20.0, "features": []}])
          == "catalog_change")

    check("hanya fitur berubah -> plan_detail_change",
          kind_of([{"name": "Pro", "amount": 20.0, "features": ["A"]}],
                  [{"name": "Pro", "amount": 20.0, "features": ["B"]}])
          == "plan_detail_change")

    check("teks berubah tapi paket sama -> page_change",
          kind_of([{"name": "Pro", "amount": 20.0, "features": []}],
                  [{"name": "Pro", "amount": 20.0, "features": []}])
          == "page_change")

    # Peristiwanya TIDAK boleh hilang, hanya klasifikasinya yang berubah.
    old = {"content_hash": "a", "plans": [{"name": "Pro", "amount": 20.0,
                                           "features": []}], "_text": "l"}
    new = {"content_hash": "b", "plans": [{"name": "Pro", "amount": 20.0,
                                           "features": []},
                                          {"name": "Max", "amount": 200.0,
                                           "features": []}]}
    res = compare(old, new, "b")
    check("peristiwa tetap tercatat lengkap di plan_events",
          any(e["type"] == "plan_added" and e["plan"] == "Max"
              for e in res["plan_events"]), f"-> {res['plan_events']}")


def test_diff() -> None:
    print("\n3. pembanding")
    old = [
        {"name": "Pro", "price_raw": "$20", "amount": 20.0, "currency": "USD",
         "period": "month", "features": ["A", "B"]},
        {"name": "Legacy", "price_raw": "$5", "amount": 5.0, "currency": "USD",
         "period": "month", "features": []},
    ]
    new = [
        {"name": "Pro", "price_raw": "$25", "amount": 25.0, "currency": "USD",
         "period": "month", "features": ["A", "C"]},
        {"name": "Max", "price_raw": "$200", "amount": 200.0, "currency": "USD",
         "period": "month", "features": []},
    ]
    events = diff_plans(old, new)
    types = {e["type"] for e in events}
    check("kenaikan harga terdeteksi", "price_changed" in types, f"-> {types}")
    check("paket baru terdeteksi", "plan_added" in types)
    check("paket hilang terdeteksi", "plan_removed" in types)
    check("perubahan fitur terdeteksi", "features_changed" in types)

    price_ev = next(e for e in events if e["type"] == "price_changed")
    check("persentase kenaikan benar (+25%)", price_ev.get("pct_change") == 25.0,
          f"-> {price_ev.get('pct_change')}")
    check("arah perubahan = up", price_ev.get("direction") == "up")

    rec = {"content_hash": "abc", "plans": new}
    check("hash sama -> tidak ada perubahan",
          compare({"content_hash": "abc", "plans": new, "_text": "x"}, rec, "x") is None)
    first = compare(None, rec, "x")
    check("rekaman pertama ditandai first_seen", first["kind"] == "first_seen")


# --------------------------------------------------------------------------- #
class _Handler(http.server.BaseHTTPRequestHandler):
    pages: dict[str, str] = {}
    robots = "User-agent: *\nDisallow: /private/\n"

    def log_message(self, *a):  # senyapkan
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/robots.txt":
            body = self.robots.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        elif self.path in self.pages:
            body = self.pages[self.path].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        else:
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _serve() -> tuple[socketserver.TCPServer, int]:
    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def _run_collector(targets_file: Path, date: str) -> dict:
    import asyncio

    from collector.run import build_parser, main_async

    args = build_parser().parse_args(
        ["--targets", str(targets_file), "--date", date, "--force",
         "--concurrency", "3"]
    )
    asyncio.run(main_async(args))
    return storage.load_run_log(date) or {}


def test_end_to_end() -> None:
    print("\n4+5. robots.txt + end-to-end")
    _Handler.pages = {
        "/pricing": render("cards.html"),
        "/api-pricing": render("apitable.html"),
        "/private/secret-pricing": render("jsonld.html"),
    }
    srv, port = _serve()
    base = f"http://127.0.0.1:{port}"
    targets_file = _TMP / "targets.yaml"
    targets_file.write_text(
        "defaults:\n  render: static\n  currency: USD\n  enabled: true\n"
        "targets:\n"
        f"  - slug: acme\n    name: Acme AI\n    vendor: Acme\n"
        f"    category: ai-coding\n    url: {base}/pricing\n"
        f"  - slug: nimbus\n    name: Nimbus API\n    vendor: Nimbus\n"
        f"    category: ai-api\n    url: {base}/api-pricing\n"
        f"  - slug: forbidden\n    name: Terlarang\n    vendor: X\n"
        f"    category: ai-api\n    url: {base}/private/secret-pricing\n"
        f"  - slug: missing\n    name: Hilang\n    vendor: X\n"
        f"    category: ai-api\n    url: {base}/tidak-ada\n",
        encoding="utf-8",
    )

    try:
        log1 = _run_collector(targets_file, "2026-08-27")
        by_slug = {e["slug"]: e for e in log1["targets"]}

        check("robots.txt Disallow dipatuhi",
              by_slug["forbidden"]["status"] == "robots_denied",
              f"-> {by_slug['forbidden']['status']}")
        check("404 dicatat sebagai http_error tanpa menjatuhkan run",
              by_slug["missing"]["status"] == "http_error")
        check("target sehat berstatus ok",
              by_slug["acme"]["status"] == "ok" and by_slug["nimbus"]["status"] == "ok")
        check("run 1: semua target baru = first_seen",
              by_slug["acme"]["change_kind"] == "first_seen")
        check("berkas current tertulis",
              (config.CURRENT_DIR / "acme.json").exists()
              and (config.CURRENT_DIR / "acme.txt").exists())
        check("arsip HTML mentah tersimpan",
              (config.RAW_DIR / "acme" / "2026-08-27.html.gz").exists())

        # --- run 2: halaman identik (hanya nonce yang berganti) --------------
        _Handler.pages["/pricing"] = render("cards.html")
        _Handler.pages["/api-pricing"] = render("apitable.html")
        log2 = _run_collector(targets_file, "2026-08-28")
        by2 = {e["slug"]: e for e in log2["targets"]}
        check("run 2: TIDAK ada perubahan palsu",
              by2["acme"]["changed"] is False and by2["nimbus"]["changed"] is False,
              f"-> acme={by2['acme']['changed']} nimbus={by2['nimbus']['changed']}")
        check("run 2: tidak ada arsip mentah baru",
              not (config.RAW_DIR / "acme" / "2026-08-28.html.gz").exists())

        # --- run 3: harga benar-benar naik -----------------------------------
        _Handler.pages["/pricing"] = render("cards.html").replace(
            "$20<span>/month</span>", "$25<span>/month</span>")
        log3 = _run_collector(targets_file, "2026-08-29")
        by3 = {e["slug"]: e for e in log3["targets"]}
        check("run 3: perubahan harga terdeteksi",
              by3["acme"]["changed"] is True
              and by3["acme"]["change_kind"] == "price_change",
              f"-> {by3['acme'].get('change_kind')}")
        check("run 3: target yang tidak berubah tetap tenang",
              by3["nimbus"]["changed"] is False)

        lines = [json.loads(x) for x in
                 config.CHANGES_LOG.read_text(encoding="utf-8").splitlines() if x]
        price_changes = [
            ln for ln in lines
            if ln["slug"] == "acme" and ln["kind"] == "price_change"
        ]
        check("changes.jsonl berisi satu perubahan harga acme",
              len(price_changes) == 1, f"-> {len(price_changes)}")
        if price_changes:
            ev = next((e for e in price_changes[0]["plan_events"]
                       if e["type"] == "price_changed"), None)
            check("perubahan tercatat: Pro 20 -> 25",
                  ev is not None and ev["from"]["amount"] == 20.0
                  and ev["to"]["amount"] == 25.0 and ev["pct_change"] == 25.0,
                  f"-> {ev}")
            check("arsip mentah versi baru tersimpan",
                  (config.RAW_DIR / "acme" / "2026-08-29.html.gz").exists())

        # --- kontrak rekaman -------------------------------------------------
        # Diekstrak dengan benar tapi tidak ikut disimpan = fitur yang mati
        # tanpa suara. Persis itu yang terjadi pada harga per-model 04-05/09:
        # log melaporkan 34 model untuk deepinfra, tapi data/current/ tidak
        # pernah memuatnya, sehingga pembanding tidak punya bahan pembanding.
        from collector.diff import RECORD_FIELDS_USED
        tersimpan = json.loads(
            (config.CURRENT_DIR / "acme.json").read_text(encoding="utf-8"))
        hilang = [k for k in RECORD_FIELDS_USED if k not in tersimpan]
        check("setiap field yang dibaca pembanding benar-benar tersimpan",
              not hilang, f"-> hilang: {hilang}")

        # --- penjaga sekali-per-hari -----------------------------------------
        import asyncio

        from collector.run import build_parser, main_async
        args = build_parser().parse_args(
            ["--targets", str(targets_file), "--date", "2026-08-29"])
        asyncio.run(main_async(args))
        log4 = storage.load_run_log("2026-08-29")
        check("penjaga sekali-per-hari: jumlah target tidak bertambah",
              len(log4["targets"]) == 4, f"-> {len(log4['targets'])}")
    finally:
        srv.shutdown()
        srv.server_close()


def test_audit_2026_09_10() -> None:
    """Temuan audit menyeluruh 10/09/2026 — semua dikunci sebelum pernah terjadi.

    Setiap butir di bawah dibuktikan dulu pada salinan repo atau pada arsip
    sungguhan, lalu diperbaiki dengan cara yang TIDAK mengubah satu angka pun
    di arsip maupun di halaman publik hari ini (dibandingkan byte-per-byte).
    """
    print("\n12. temuan audit 10/09")
    import io
    from contextlib import redirect_stdout

    from collector.diff import _structured_key

    # --- 1. pembanding halaman tipis tidak boleh crash ----------------------
    # Dua paket bernama sama, satu currency "USD" satu None: sorted() dulu
    # melempar TypeError. 13 dari 140 rekaman nyata punya pasangan begini.
    rec = {"content_hash": "h", "text_bytes": 1, "parser_version":
           config.PARSER_VERSION, "plans": [
               {"name": "Pro", "amount": 20.0, "currency": "USD", "period": "month"},
               {"name": "Pro", "amount": 20.0, "currency": None, "period": None},
               {"name": "Free", "amount": None, "currency": None, "period": None},
               {"name": "Free", "amount": 0.0, "currency": "USD", "period": None},
           ], "models": [
               {"key": "m", "prices": {"input": {"amount": None}}},
               {"key": "m", "prices": {"input": {"amount": 1.0}}},
           ]}
    galat = None
    try:
        _structured_key(rec)
    except Exception as exc:  # noqa: BLE001
        galat = exc
    check("halaman tipis + nama ganda ber-None: tidak crash",
          galat is None, f"-> {galat!r}")
    kembar = json.loads(json.dumps(rec))
    kembar["plans"] = list(reversed(kembar["plans"]))
    check("halaman tipis, isi sama (urutan beda) -> tetap tenang",
          compare(rec, kembar, "") is None)
    naik = json.loads(json.dumps(rec))
    naik["plans"][0]["amount"] = 25.0
    check("halaman tipis, harga bergerak -> tetap terdeteksi",
          compare(rec, naik, "") is not None)

    # --- 2. parser_upgrade tidak boleh tampil / dihitung --------------------
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site
    import gate_status

    upg = {"date": "2026-09-10", "slug": "xata", "name": "Xata",
           "url": "https://x.test", "kind": "parser_upgrade",
           "plan_events": [{"type": "price_changed", "plan": "8xlarge",
                            "from": {"raw": "$112", "amount": 112.0},
                            "to": {"raw": "$1121", "amount": 1121.0},
                            "pct_change": 900.89}],
           "model_events": []}
    asli = dict(upg, kind="price_change", slug="acme", name="Acme")
    rows = build_site.recent_rows([upg, asli], set(), "2026-09-10")
    check("parser_upgrade TIDAK tampil di tabel perubahan publik",
          [r["vendor"] for r in rows] == ["Acme"], f"-> {rows}")
    check("parser_upgrade TIDAK jadi 'perubahan terakhir'",
          ("xata", "8xlarge") not in build_site.last_moves([upg], set()))
    check("perubahan harga biasa tetap tampil",
          ("acme", "8xlarge") in build_site.last_moves([asli], set()))

    config.CHANGES_DIR.mkdir(parents=True, exist_ok=True)
    simpan = (config.CHANGES_LOG.read_text(encoding="utf-8")
              if config.CHANGES_LOG.exists() else None)
    config.CHANGES_LOG.write_text(json.dumps(upg) + "\n", encoding="utf-8")
    buf = io.StringIO()
    old_argv = sys.argv
    try:
        sys.argv = ["gate_status.py"]
        with redirect_stdout(buf):
            gate_status.main()
    finally:
        sys.argv = old_argv
        if simpan is None:
            config.CHANGES_LOG.unlink()
        else:
            config.CHANGES_LOG.write_text(simpan, encoding="utf-8")
    check("gerbang bulan ke-3 tidak menghitung parser_upgrade",
          "**0 / 100**" in buf.getvalue(), f"-> {buf.getvalue()[:300]!r}")

    # --- 3. koreksi yang disunting tangan tidak boleh menjatuhkan run -------
    path = config.CHANGES_DIR / "corrections.jsonl"
    path.write_text('[1, 2]\n"x"\n{bukan json}\n'
                    + json.dumps({"date": "2026-09-01", "slug": "a"}) + "\n",
                    encoding="utf-8")
    galat, got = None, None
    try:
        got = storage.load_corrections()
    except Exception as exc:  # noqa: BLE001
        galat = exc
    path.unlink()
    check("baris koreksi bukan-objek tidak menjatuhkan pemanggil",
          galat is None, f"-> {galat!r}")
    check("baris koreksi yang sah tetap terbaca",
          got == {("2026-09-01", "a", "price_change")}, f"-> {got}")

    # --- 4. pesan commit kosong tidak boleh membatalkan arsip ---------------
    import push_snapshot
    check("pesan kosong -> pesan cadangan (git menolak -m \"\")",
          push_snapshot.commit_message(["x", ""]) == push_snapshot.FALLBACK_MESSAGE)
    check("tanpa argumen -> pesan cadangan",
          push_snapshot.commit_message(["x"]) == push_snapshot.FALLBACK_MESSAGE)
    check("pesan normal dipakai apa adanya",
          push_snapshot.commit_message(["x", "data: snapshot 2026-09-10"])
          == "data: snapshot 2026-09-10")


class _Handler429(http.server.BaseHTTPRequestHandler):
    hits = 0

    def log_message(self, *a):  # senyapkan
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/robots.txt":
            body, code = b"User-agent: *\nAllow: /\n", 200
        else:
            type(self).hits += 1
            body, code = b"slow down", 429
        self.send_response(code)
        if code == 429:
            self.send_header("Retry-After", "3600")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_refusal_is_final_for_the_day() -> None:
    """429/4xx = kembali besok. Bukan diulang, bukan dicoba lagi sore.

    Riwayat 27/08-02/09/2026: devin & windsurf menjawab 429 setiap hari.
    Kode lama mengulang dua kali per eksekusi (Retry-After dibatasi 120 detik
    walau server meminta satu jam), lalu run cadangan sore mengulang lagi —
    sampai 6 permintaan per hari ke halaman yang sudah menolak, dan tidak
    sekali pun berhasil. Aturan kita: maksimal SATU permintaan per halaman
    per hari, termasuk permintaan yang ditolak.
    """
    print("\n13. penolakan server berlaku untuk sehari")
    import asyncio

    from collector.run import build_parser, main_async

    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler429)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    targets_file = _TMP / "targets-429.yaml"
    targets_file.write_text(
        "targets:\n"
        f"  - slug: sibuk\n    name: Sibuk\n    vendor: X\n"
        f"    category: ai-api\n    url: http://127.0.0.1:{port}/pricing\n",
        encoding="utf-8")
    try:
        _Handler429.hits = 0
        args = build_parser().parse_args(
            ["--targets", str(targets_file), "--date", "2026-09-10"])
        asyncio.run(main_async(args))
        log = storage.load_run_log("2026-09-10")
        e = {x["slug"]: x for x in log["targets"]}["sibuk"]
        check("429 dicatat sebagai http_error",
              e["status"] == "http_error" and e["http_status"] == 429,
              f"-> {e.get('status')} {e.get('http_status')}")
        check("429 TIDAK diulang dalam eksekusi yang sama",
              _Handler429.hits == 1, f"-> {_Handler429.hits} permintaan")
        check("Retry-After ikut dicatat untuk pemeriksa",
              "3600" in (e.get("reason") or ""), f"-> {e.get('reason')}")

        # run cadangan sore, tanggal sama, tanpa --force
        asyncio.run(main_async(args))
        check("run cadangan sore TIDAK meminta ulang halaman yang menolak",
              _Handler429.hits == 1, f"-> {_Handler429.hits} permintaan")

        # --force tetap bisa dipakai pemilik secara sadar
        forced = build_parser().parse_args(
            ["--targets", str(targets_file), "--date", "2026-09-10", "--force"])
        asyncio.run(main_async(forced))
        check("--force tetap mengulang (keputusan manusia, bukan otomatis)",
              _Handler429.hits == 2, f"-> {_Handler429.hits} permintaan")
    finally:
        srv.shutdown()
        srv.server_close()

    from collector.run import _refused_today
    check("galat jaringan TETAP boleh dicoba sore (bukan penolakan)",
          not _refused_today({"status": "network_error", "http_status": None}))
    check("HTTP 503 TETAP boleh dicoba sore (gangguan sementara)",
          not _refused_today({"status": "http_error", "http_status": 503}))
    check("HTTP 403 dianggap penolakan untuk hari ini",
          _refused_today({"status": "http_error", "http_status": 403}))


def test_empat_digit_tanpa_koma() -> None:
    """Harga >= 4 digit tanpa koma pernah terpotong di digit ke-3 (15/09/2026).

    Gejala: `$1500` terbaca 150, `$ 1121` terbaca 112, `$1343` terbaca 134.
    Sebabnya alternatif pertama PRICE_RE memakai `(?:,\\d{3})*` — cocok TANPA
    koma sama sekali — dan regex mengambil alternatif pertama yang cocok.
    Tiga angka salah ikut terbit di halaman publik: Xata 8xlarge $112 (padahal
    $1121, sesuai $1,536/jam x 730), Paperspace V100 $134 (padahal $1343),
    Synthesia Studio Avatars $100 (padahal $1000).

    Yang paling berbahaya bukan angkanya salah, melainkan dua akibatnya:
    perubahan notasi `$1343` -> `$1,343` terbaca sebagai lonjakan +902%, dan
    kenaikan sungguhan `$1343` -> `$1349` tidak terlihat sama sekali karena
    keduanya terbaca 134.
    """
    print("\n14. harga empat digit tanpa koma")
    from collector.extract import parse_price

    for teks, harap in [
        ("$1500/mo", 1500.0),        # dulu 150
        ("$ 1121", 1121.0),          # dulu 112  (Xata)
        ("$1343 / month", 1343.0),   # dulu 134  (Paperspace)
        ("$1000/year", 1000.0),      # dulu 100  (Synthesia)
        ("$2000.50", 2000.5),        # dulu 200,5
        ("$12345", 12345.0),         # dulu 123
    ]:
        check(f"{teks!r} terbaca utuh", parse_price(teks)[0] == harap,
              f"-> {parse_price(teks)[0]}")

    # Yang sudah benar TIDAK BOLEH berubah — ini syarat "meningkatkan, bukan
    # merusak". Termasuk harga API per-token yang halus (PARSER_VERSION 2).
    for teks, harap in [
        ("$1,500/mo", 1500.0),
        ("$1,234,567", 1234567.0),
        ("$150", 150.0),
        ("$12.50", 12.5),
        ("$0.000012", 0.000012),
        ("Rp 150", 150.0),
        ("$1.5k", 1500.0),           # sufiks k tetap dikali seribu
        ("$0", 0.0),
    ]:
        check(f"{teks!r} tetap seperti sebelumnya", parse_price(teks)[0] == harap,
              f"-> {parse_price(teks)[0]}")

    # Perubahan NOTASI bukan perubahan harga.
    lama = [{"name": "Growth", "amount": parse_price("$1343")[0],
             "price_raw": "$1343"}]
    baru = [{"name": "Growth", "amount": parse_price("$1,343")[0],
             "price_raw": "$1,343"}]
    ev = [e for e in diff_plans(lama, baru) if e["type"] == "price_changed"]
    check("notasi $1343 -> $1,343 BUKAN perubahan harga", ev == [], f"-> {ev}")

    # Kenaikan sungguhan yang dulu tak terlihat, kini terbaca.
    naik = [{"name": "Growth", "amount": parse_price("$1349")[0],
             "price_raw": "$1349"}]
    ev = [e for e in diff_plans(lama, naik) if e["type"] == "price_changed"]
    check("kenaikan $1343 -> $1349 kini terdeteksi", len(ev) == 1, f"-> {ev}")

    # Penanda versi pembaca WAJIB ikut naik, kalau tidak hari pertama setelah
    # perbaikan ini akan mencatat 3 "kenaikan harga" palsu (§10.6).
    check("PARSER_VERSION dinaikkan bersama perubahan pembaca",
          config.PARSER_VERSION >= 4, f"-> {config.PARSER_VERSION}")


def test_halaman_publik_16_09() -> None:
    """Mutu tampilan halaman publik — diperbaiki 16/09/2026.

    Empat keluhan nyata dari membaca halaman itu sebagai pengunjung:
      * 180 dari 185 baris "perubahan harga" adalah sewa GPU, sehingga empat
        perubahan software yang justru jadi inti proyek ini tenggelam;
      * 9 baris Paperspace bertanda `period: month` tampil di bawah judul
        "Sewa GPU per jam" — angkanya benar, penyajiannya berbohong;
      * DeepInfra 07/09 tampil DUA KALI (sekali sebagai paket, sekali sebagai
        baris tabel model) dengan angka yang sama persis;
      * judul bagian seperti "Storage Pricing" terbaca sebagai produk.
    """
    print("\n15. mutu halaman publik")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site

    from collector.config import Target

    # --- satuan ditulis apa adanya, yang kosong tidak ditebak ---------------
    check("period 'hour' -> 'per hour'", build_site.periode_label("hour") == "per hour")
    check("period 'month' -> 'per month'",
          build_site.periode_label("month") == "per month")
    check("tanpa period -> 'not stated', BUKAN ditebak per jam",
          build_site.periode_label(None) == "not stated")

    # --- baris sewa: periode ikut, judul bagian disaring --------------------
    rec = {"slug": "gpu-uji", "plans": [
        {"name": "H100 SXM", "amount": 2.5, "price_raw": "$2.50", "period": "hour"},
        {"name": "GPU+", "amount": 298.0, "price_raw": "$298", "period": "month"},
        {"name": "Storage Pricing", "amount": 0.1, "price_raw": "$0.10",
         "period": "hour"},                      # judul bagian, bukan produk
        {"name": "Tanpa harga", "amount": None, "price_raw": ""},
    ]}
    (config.CURRENT_DIR).mkdir(parents=True, exist_ok=True)
    (config.CURRENT_DIR / "gpu-uji.json").write_text(
        json.dumps(rec), encoding="utf-8")
    targets = {"gpu-uji": Target(slug="gpu-uji", name="GPU Uji",
                                 url="https://gpu.test/pricing",
                                 category="gpu-rental")}
    rows = build_site.gpu_rows(targets, {})
    nama = [r["item"] for r in rows]
    check("judul bagian 'Storage Pricing' tidak tampil di halaman publik",
          "Storage Pricing" not in nama, f"-> {nama}")
    check("kartu sungguhan tetap tampil", "H100 SXM" in nama, f"-> {nama}")
    check("baris tanpa angka tidak tampil", "Tanpa harga" not in nama)
    satuan = {r["item"]: r["satuan"] for r in rows}
    check("harga bulanan TIDAK diberi label per jam",
          satuan.get("GPU+") == "per month", f"-> {satuan}")
    check("baris per jam tetap per jam", satuan.get("H100 SXM") == "per hour")
    (config.CURRENT_DIR / "gpu-uji.json").unlink()

    # --- satu pergerakan, satu baris ---------------------------------------
    kembar = [
        {"date": "2026-09-07", "vendor": "DeepInfra", "url": "https://d.test",
         "item": "DeepSeek-V4", "dari": "$0.08", "ke": "$0.06", "pct": -25},
        {"date": "2026-09-07", "vendor": "DeepInfra", "url": "https://d.test",
         "item": "DeepSeek-V4 · $ per 1m input tokens", "dari": "$0.08",
         "ke": "$0.06", "pct": -25},
    ]
    sisa = build_site._buang_kembar(kembar)
    check("baris kembar (paket + baris tabel) tampil sekali saja",
          len(sisa) == 1, f"-> {sisa}")
    check("yang dipertahankan adalah yang menyebut kolom harganya",
          " · " in sisa[0]["item"], f"-> {sisa[0]['item']}")
    beda = build_site._buang_kembar([
        kembar[0], dict(kembar[0], ke="$0.07")])
    check("angka berbeda TIDAK ikut dibuang", len(beda) == 2, f"-> {beda}")

    # --- software vs GPU dipisah -------------------------------------------
    ubah = [
        {"date": "2026-09-16", "slug": "vast-ai", "name": "Vast.ai",
         "url": "https://v.test", "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "H100", "from": {"raw": "$1"},
              "to": {"raw": "$2"}}]},
        {"date": "2026-09-16", "slug": "airbyte", "name": "Airbyte",
         "url": "https://a.test", "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "Standard", "from": {"raw": "$10"},
              "to": {"raw": "$20"}}]},
    ]
    rows = build_site.recent_rows(ubah, set(), "2026-09-16", {"vast-ai"})
    sw = [r for r in rows if not r["gpu"]]
    gpu = [r for r in rows if r["gpu"]]
    check("perubahan software terpisah dari GPU",
          [r["vendor"] for r in sw] == ["Airbyte"]
          and [r["vendor"] for r in gpu] == ["Vast.ai"], f"-> {rows}")

    # --- tanggal yang ditampilkan = kapan terakhir MENGAMBIL ----------------
    (config.RUNS_DIR).mkdir(parents=True, exist_ok=True)
    (config.RUNS_DIR / "2026-09-16.json").write_text("{}", encoding="utf-8")
    check("tanggal diambil dari log eksekusi, bukan log perubahan",
          build_site.tanggal_rekaman_terakhir("2026-09-01") == "2026-09-16")
    (config.RUNS_DIR / "2026-09-16.json").unlink()
    kosong = _TMP / "runs-kosong"
    kosong.mkdir(exist_ok=True)
    asli = config.RUNS_DIR
    try:
        config.RUNS_DIR = kosong
        check("tanpa log eksekusi: pakai cadangan, bukan meledak",
              build_site.tanggal_rekaman_terakhir("2026-09-01") == "2026-09-01")
    finally:
        config.RUNS_DIR = asli

    # --- kewajiban hukum & kepercayaan di halaman --------------------------
    halaman = build_site.build_html(
        tanggal="2026-09-16", hari=21, halaman=135, angka=5,
        gpu=[], gpu_lain=[], model=[], lain=[], terbaru=[], terbaru_gpu=[],
        repo="https://github.com/szeto214/ai-pricing-tracker", parser_version=4)
    check("halaman menyatakan merek dagang milik pemiliknya",
          "belong to their respective owners" in halaman
          and "not affiliated with" in halaman)
    check("halaman menyediakan jalur lapor kesalahan",
          "issues/new" in halaman, "-> tautan laporan hilang")
    check("halaman menyebut tanggalnya UTC", "Dates in UTC" in halaman)
    check("halaman menyebut versi pembaca angka",
          "parser version: 4" in halaman)
    check("halaman tetap menyatakan tidak ada pelacakan",
          "no tracking" in halaman)


def test_halaman_per_tool_17_09() -> None:
    """Satu halaman per tool — dikerjakan 17/09/2026.

    Alasannya bukan kosmetik. Statistik GitHub 14 hari (diperiksa 16/09)
    menunjukkan 1 pengunjung unik, dan itu pemiliknya sendiri. Halaman utama
    tidak akan pernah muncul untuk pencarian "cursor pricing history",
    sedangkan halaman yang KHUSUS membahas satu tool bisa. Arsipnya sudah
    mampu merekonstruksi riwayat per item — 62 item punya riwayat, Vast.ai
    sampai 15 titik dalam 22 hari — dan sampai hari ini semua itu terkubur
    di satu tabel besar bercampur 135 tool lain.

    Syarat yang dikunci di sini: halaman tool TIDAK boleh memuat tanggal hari
    ini (kalau tidak, 135 berkas berubah tiap hari tanpa menambah informasi),
    tidak boleh memuat angka yang tidak ada di arsip, dan target yang
    dinonaktifkan tidak boleh meninggalkan halaman yatim.
    """
    print("\n16. halaman per tool + sitemap")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site

    from collector.config import Target

    # --- mata uang tidak boleh hilang, tapi juga tidak boleh dikarang ------
    check("angka telanjang + USD -> $ (dua-duanya dari rekaman yang sama)",
          build_site.uang("40", "USD") == "$40")
    check("yang sudah bersimbol tidak diberi simbol dua kali",
          build_site.uang("$40", "USD") == "$40")
    check("mata uang tidak diketahui -> apa adanya, tidak ditebak",
          build_site.uang("40", None) == "40")
    check("GBP dan EUR ikut dikenali",
          build_site.uang("13", "GBP") == "£13"
          and build_site.uang("16", "EUR") == "€16")
    check("mata uang tak bersimbol ditulis kodenya",
          build_site.uang("500", "SGD") == "500 SGD")

    # --- riwayat per tool: dikoreksi & parser_upgrade tidak ikut -----------
    ubah = [
        {"date": "2026-09-03", "slug": "acme", "name": "Acme", "url": "u",
         "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "Pro",
              "from": {"raw": "$20"}, "to": {"raw": "$25"}, "pct_change": 25}]},
        {"date": "2026-09-05", "slug": "acme", "name": "Acme", "url": "u",
         "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "Pro",
              "from": {"raw": "$25"}, "to": {"raw": "$30"}, "pct_change": 20}]},
        {"date": "2026-09-06", "slug": "acme", "name": "Acme", "url": "u",
         "kind": "parser_upgrade", "plan_events": [      # hari pembaca naik
             {"type": "price_changed", "plan": "Pro",
              "from": {"raw": "$30"}, "to": {"raw": "$300"}}]},
        {"date": "2026-09-07", "slug": "acme", "name": "Acme", "url": "u",
         "kind": "price_change", "plan_events": [        # nanti dikoreksi
             {"type": "price_changed", "plan": "Pro",
              "from": {"raw": "$30"}, "to": {"raw": "$0"}}]},
    ]
    riwayat = build_site.riwayat_per_slug(
        ubah, {("2026-09-07", "acme", "price_change")})
    tgl = [r["date"] for r in riwayat.get("acme", [])]
    check("riwayat tool: terbaru dulu", tgl == ["2026-09-05", "2026-09-03"],
          f"-> {tgl}")
    check("hari kenaikan versi pembaca TIDAK masuk riwayat publik",
          "2026-09-06" not in tgl, f"-> {tgl}")
    check("peristiwa yang sudah dikoreksi TIDAK masuk riwayat publik",
          "2026-09-07" not in tgl, f"-> {tgl}")

    # --- isi halaman --------------------------------------------------------
    rec = {"slug": "acme", "plans": [
        {"name": "Pro", "amount": 30.0, "price_raw": "30", "currency": "USD",
         "period": "month"},
        {"name": "Pricing", "amount": 1.0, "price_raw": "$1"},   # judul bagian
    ], "models": []}
    t = Target(slug="acme", name="Acme AI", url="https://acme.test/pricing",
               category="ai-coding")
    halaman = build_site.tool_page(t, rec, riwayat["acme"], "2026-08-27",
                                   "https://github.com/u/r", 4)
    check("judul halaman menyebut nama toolnya (ini yang dicari di mesin pencari)",
          "<title>Acme AI pricing history" in halaman)
    check("harga tampil dengan mata uangnya", ">$30<" in halaman, "-> $30 hilang")
    check("judul bagian tidak dipajang sebagai produk",
          ">Pricing<" not in halaman)
    check("menautkan balik ke halaman harga resmi",
          'href="https://acme.test/pricing"' in halaman)
    check("punya canonical supaya tidak dianggap halaman ganda",
          '<link rel="canonical"' in halaman)
    check("menyatakan merek dagang milik pemiliknya",
          "belong to their respective owners" in halaman
          and "not affiliated with" in halaman)
    check("menyediakan jalur lapor kesalahan", "issues/new" in halaman)
    hari_ini = dt.date.today().isoformat()
    check("TIDAK memuat tanggal hari ini (supaya tidak berubah tiap hari)",
          hari_ini not in halaman, f"-> {hari_ini} muncul di halaman")

    kosong = build_site.tool_page(t, rec, [], "2026-08-27",
                                  "https://github.com/u/r", 4)
    check("tool yang belum pernah berubah harga: dijawab jujur, bukan kosong",
          "No price change recorded" in kosong)

    # --- kumpulan halaman + sitemap ----------------------------------------
    (config.CURRENT_DIR).mkdir(parents=True, exist_ok=True)
    (config.CURRENT_DIR / "acme.json").write_text(json.dumps(rec), encoding="utf-8")
    (config.CURRENT_DIR / "mati.json").write_text(json.dumps(rec), encoding="utf-8")
    targets = {
        "acme": t,
        "mati": Target(slug="mati", name="Sudah Nonaktif",
                       url="https://mati.test/pricing", enabled=False),
    }
    berkas = build_site.build_pages(targets, ubah, set(), "2026-08-27",
                                    "2026-09-16")
    check("satu halaman untuk tiap target aktif", "t/acme.html" in berkas)
    check("target nonaktif TIDAK dibuatkan halaman", "t/mati.html" not in berkas)
    check("sitemap ikut dihasilkan", "sitemap.xml" in berkas)
    sm = berkas["sitemap.xml"]
    check("sitemap memuat halaman tool", "/t/acme.html" in sm, f"-> {sm[:200]}")
    check("sitemap memuat halaman utama", "<loc>https://" in sm)
    check("sitemap tidak memuat halaman target nonaktif", "/t/mati.html" not in sm)
    (config.CURRENT_DIR / "acme.json").unlink()
    (config.CURRENT_DIR / "mati.json").unlink()

    # --- daftar tool di halaman utama (jalan masuk mesin pencari) ----------
    daftar = build_site.daftar_tool(targets, riwayat)
    # --- tabel harus terbaca di ponsel ------------------------------------
    # 18/09/2026: diukur pada layar 390px, SEMUA tabel memotong kolom
    # harganya. Halaman "CodeRabbit" hanya memperlihatkan tanggal dan nama
    # item; Dari/Ke/Selisih ada di luar layar. Pengunjung dari Google
    # (mayoritas ponsel) tidak pernah melihat satu angka pun lalu pergi.
    tbl = build_site.table(["Date (UTC)", "Item", "From"],
                           [["2026-09-03", ("CodeRabbit Agent", "wrap-ok"),
                             "$0.50"]])
    for label in ("Date (UTC)", "Item", "From"):
        check(f"tiap sel membawa label kolomnya ({label})",
              f'data-label="{build_site.esc(label)}"' in tbl, f"-> {tbl[:200]}")
    check("kelas kolom tetap dipakai", 'class="wrap-ok"' in tbl)
    check("CSS mengubah baris jadi kartu di layar sempit",
          "@media(max-width:640px)" in build_site.CSS
          and "content:attr(data-label)" in build_site.CSS)
    check("tabel kosong tetap menjawab, bukan tabel hampa",
          build_site.table(["a"], [], kosong="Nothing yet.")
          == '<p class="dim">Nothing yet.</p>')

    # --- halaman utama tidak boleh jadi gudang -----------------------------
    banyak = [{"date": "2026-09-16", "vendor": "V", "url": "u",
               "item": f"item {i}", "dari": "$1", "ke": "$2", "pct": 1,
               "gpu": True} for i in range(50)]
    tampil, sisa = build_site.potong(banyak, build_site.MAX_BARIS_INDEKS)
    check("baris berlebih dipotong di halaman utama",
          len(tampil) == build_site.MAX_BARIS_INDEKS and sisa == 50 - len(tampil),
          f"-> {len(tampil)}, sisa {sisa}")
    check("jumlah yang tidak ditampilkan SELALU disebutkan, tidak dihilangkan diam-diam",
          "50" in build_site.catatan_sisa(sisa, 50))
    check("kalau muat semua, tidak ada catatan menggantung",
          build_site.potong([1, 2], 40) == ([1, 2], 0)
          and build_site.catatan_sisa(0, 2) == "")

    # --- verifikasi Search Console harus bertahan tiap kali dibangun ulang -
    check("token verifikasi Search Console terpasang di halaman utama",
          build_site.GOOGLE_SITE_VERIFICATION
          and build_site.meta_verifikasi()
          == '<meta name="google-site-verification" content='
             f'"{build_site.GOOGLE_SITE_VERIFICATION}">',
          f"-> {build_site.meta_verifikasi()}")
    utama = build_site.build_html(
        tanggal="2026-09-17", hari=22, halaman=135, angka=5,
        gpu=[], gpu_lain=[], model=[], lain=[], terbaru=[], terbaru_gpu=[],
        repo="https://github.com/u/r", parser_version=4, daftar="")
    check("tag verifikasi ikut tertulis di halaman yang dibangun",
          build_site.GOOGLE_SITE_VERIFICATION in utama)
    asli = build_site.GOOGLE_SITE_VERIFICATION
    try:
        build_site.GOOGLE_SITE_VERIFICATION = ""
        check("tanpa token: tidak ada tag kosong yang menggantung",
              build_site.meta_verifikasi() == "")
    finally:
        build_site.GOOGLE_SITE_VERIFICATION = asli

    check("kategori diberi label yang dimengerti pembaca",
          build_site.label_kategori("ai-api") == "AI model APIs")
    check("kategori yang belum punya label tampil apa adanya, bukan hilang",
          build_site.label_kategori("kategori-baru") == "kategori-baru")
    check("halaman utama menautkan halaman tool", 'href="t/acme.html"' in daftar)
    check("target nonaktif tidak ikut ditautkan", "t/mati.html" not in daftar)


def test_feed_dan_penyaring_18_09() -> None:
    """Alasan untuk kembali — RSS, penyaring tool, gerbang tiga lapis (18/09).

    Sampai hari ini tidak ada satu pun cara bagi pembaca untuk tahu ada
    perubahan harga tanpa membuka situsnya sendiri setiap hari. RSS dipilih
    karena cocok dengan syarat pemilik sejak hari pertama: tanpa akun, tanpa
    alamat email, tanpa "pelanggan yang harus dilayani".

    Yang dikunci di sini: feed tidak boleh berubah kalau arsipnya tidak
    berubah (kalau memakai jam dinding, tiap hari muncul diff palsu), feed
    software tidak boleh tenggelam oleh GPU, dan peristiwa yang sudah
    dikoreksi maupun `parser_upgrade` tidak boleh ikut tersiar.
    """
    print("\n17. feed RSS, penyaring tool, gerbang tiga lapis")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site

    ubah = [
        {"date": "2026-09-16", "slug": "airbyte", "name": "Airbyte",
         "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "Standard",
              "from": {"raw": "10.00", "currency": "USD"},
              "to": {"raw": "20.00", "currency": "USD"}, "pct_change": 100}]},
        {"date": "2026-09-16", "slug": "vast-ai", "name": "Vast.ai",
         "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "H100",
              "from": {"raw": "$1"}, "to": {"raw": "$2"}, "pct_change": 100}]},
        {"date": "2026-09-15", "slug": "acme", "name": "Acme",
         "kind": "parser_upgrade", "plan_events": [
             {"type": "price_changed", "plan": "Pro",
              "from": {"raw": "$1"}, "to": {"raw": "$9"}}]},
        {"date": "2026-09-14", "slug": "acme", "name": "Acme",
         "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "Pro",
              "from": {"raw": "$1"}, "to": {"raw": "$3"}}]},
    ]
    koreksi = {("2026-09-14", "acme", "price_change")}
    sw = build_site.isi_feed(ubah, koreksi, {"vast-ai"}, gpu=False)
    gpu = build_site.isi_feed(ubah, koreksi, {"vast-ai"}, gpu=True)
    check("feed software tidak memuat sewa GPU",
          [b["slug"] for b in sw] == ["airbyte"], f"-> {[b['slug'] for b in sw]}")
    check("feed GPU memuat GPU saja",
          [b["slug"] for b in gpu] == ["vast-ai"], f"-> {gpu}")
    check("hari kenaikan versi pembaca tidak ikut tersiar",
          all(b["date"] != "2026-09-15" for b in sw + gpu))
    check("peristiwa yang sudah dikoreksi tidak ikut tersiar",
          all(b["slug"] != "acme" for b in sw), f"-> {sw}")

    xml = build_site.feed(sw, judul="Uji", keterangan="Uji", jalur_diri="feed.xml")
    check("feed berupa XML yang sah", _xml_sah(xml), f"-> {xml[:200]}")
    check("butir feed menautkan ke halaman tool",
          "t/airbyte.html" in xml)
    check("angka lama dan baru ikut di isi feed",
          "$10.00" in xml and "$20.00" in xml, f"-> {xml[:400]}")
    check("tanggal RSS dibentuk dari tanggal arsip, bukan jam dinding",
          build_site.waktu_rfc822("2026-09-16")
          == "Wed, 16 Sep 2026 00:00:00 +0000",
          f"-> {build_site.waktu_rfc822('2026-09-16')}")
    check("membangun feed dua kali menghasilkan berkas identik",
          xml == build_site.feed(sw, judul="Uji", keterangan="Uji",
                                 jalur_diri="feed.xml"))

    # --- penyaring daftar tool -------------------------------------------
    from collector.config import Target
    targets = {"cursor": Target(slug="cursor", name="Cursor",
                                url="https://c.test/pricing",
                                category="ai-coding")}
    daftar = build_site.daftar_tool(targets, {})
    check("daftar tool bisa disaring (tiap tool membawa namanya)",
          'data-nama="cursor"' in daftar, f"-> {daftar[:200]}")
    check("kotak pencarian disembunyikan sampai JavaScript menyalakannya",
          'id="cari"' in daftar and "hidden" in daftar)
    check("tanpa JavaScript daftarnya tetap utuh (tidak disembunyikan CSS)",
          ".tool[hidden]" in build_site.CSS and ".tool{display:inline-block"
          in build_site.CSS)


def test_gerbang_tiga_lapis() -> None:
    """Gerbang dilaporkan tiga lapis, tidak dijumlahkan (keputusan 15/09).

    Paket software, harga per-baris API, dan sewa GPU bergerak dengan laju
    yang sama sekali berbeda. Menjumlahkannya membuat GPU — yang bergerak
    nyaris tiap hari — menutupi dua lapis lain, dan gerbangnya kehilangan
    arti persis seperti sebelum 03/09.
    """
    print("\n17b. gerbang tiga lapis")
    import io
    from contextlib import redirect_stdout

    sys.path.insert(0, str(ROOT / "scripts"))
    import gate_status

    simpan = (config.CHANGES_LOG.read_text(encoding="utf-8")
              if config.CHANGES_LOG.exists() else None)
    baris = [
        {"date": "2026-09-16", "slug": "acme", "name": "Acme",
         "kind": "price_change", "plan_events": [
             {"type": "price_changed", "plan": "Pro", "from": {"raw": "$1"},
              "to": {"raw": "$2"}}], "model_events": []},
        {"date": "2026-09-16", "slug": "nimbus", "name": "Nimbus",
         "kind": "price_change", "plan_events": [], "model_events": [
             {"type": "model_price_changed", "model": "m1", "changes": [
                 {"field": "input", "from": {"raw": "$1"}, "to": {"raw": "$2"}},
                 {"field": "output", "from": {"raw": "$3"}, "to": {"raw": "$4"}}]}]},
    ]
    config.CHANGES_DIR.mkdir(parents=True, exist_ok=True)
    config.CHANGES_LOG.write_text(
        "\n".join(json.dumps(b) for b in baris) + "\n", encoding="utf-8")
    buf, old = io.StringIO(), sys.argv
    try:
        sys.argv = ["gate_status.py"]
        with redirect_stdout(buf):
            gate_status.main()
    finally:
        sys.argv = old
        if simpan is None:
            config.CHANGES_LOG.unlink()
        else:
            config.CHANGES_LOG.write_text(simpan, encoding="utf-8")
    keluaran = buf.getvalue()
    check("paket software dilaporkan sendiri",
          "**Paket software**: **1 / 100**" in keluaran, f"-> {keluaran[:400]}")
    check("harga per-baris API dilaporkan sendiri (2 angka)",
          "**Harga per-baris API**" in keluaran and "(2 angka)" in keluaran,
          f"-> {keluaran[:400]}")
    check("sewa GPU tetap lapis terpisah", "**Sewa GPU**" in keluaran)
    check("ketiganya tidak dijumlahkan jadi satu angka",
          "TIDAK dijumlahkan" in keluaran)


def _xml_sah(teks: str) -> bool:
    import xml.dom.minidom
    try:
        xml.dom.minidom.parseString(teks)
        return True
    except Exception:  # noqa: BLE001
        return False


def test_kartu_berisi_tabel_18_09() -> None:
    """Judul bagian yang memuat tabel harga bukan paket (18/09/2026).

    Kartu seperti itu mengambil angka dari BARIS PERTAMA tabelnya, jadi ia
    bergerak setiap kali vendor menambah baris, menghapus baris, atau menukar
    kolom — padahal tidak ada harga yang berubah. Fireworks AI melakukannya
    tiga kali dengan kartu yang sama:

      01/09  $0.66 -> $1.86   baris pertama tabel dihapus vendor
      16/09  $1.86 -> $4.86   model baru disisipkan di baris teratas
      18/09  $7.00 -> $0.134  kolom tabel berubah jadi per-menit

    Ketiganya tercatat sebagai perubahan harga software, ketiganya palsu, dan
    ketiganya harus dikoreksi belakangan. Pemeriksaannya STRUKTURAL: kalau
    harga kartu hanya ada DI DALAM tabelnya, itu bagian halaman, bukan paket.
    Angkanya tidak hilang — tabelnya tetap dibaca terpisah sebagai baris model.
    """
    print("\n18. kartu judul bagian yang memuat tabel")
    from bs4 import BeautifulSoup

    from collector.extract import extract_dom

    html = """
    <body>
      <section>
        <h2>On demand deployments</h2>
        <table>
          <tr><th>GPU Type</th><th>Price ($) per minute</th></tr>
          <tr><td>H100 80 GB GPU</td><td>$0.134</td></tr>
          <tr><td>B200 180 GB GPU</td><td>$0.217</td></tr>
        </table>
      </section>
      <div>
        <h3>Pro</h3>
        <p>$20 / month</p>
        <table>
          <tr><th>Feature</th><th>Included</th></tr>
          <tr><td>Seats</td><td>5</td></tr>
        </table>
      </div>
    </body>"""
    plans = extract_dom(BeautifulSoup(html, "lxml"))
    nama = [p.name for p in plans]
    check("judul bagian berisi tabel TIDAK jadi paket",
          "On demand deployments" not in nama, f"-> {nama}")
    check("paket sungguhan yang harganya di luar tabel tetap terbaca",
          "Pro" in nama, f"-> {nama}")
    harga = {p.name: p.amount for p in plans}
    check("harga paket sungguhan tidak ikut berubah",
          harga.get("Pro") == 20.0, f"-> {harga}")

    # Kartu yang ditolak tetap menghabiskan kuota kartu. Tanpa ini, penolakan
    # diam-diam membuka tempat bagi kartu sampah lain di bawahnya — terukur
    # 18/09: 61 "paket" baru muncul di 17 situs sebelum dijaga.
    banyak = "".join(
        f"<section><h2>Bagian {i}</h2><table><tr><td>x</td>"
        f"<td>${i}.00</td></tr></table></section>" for i in range(30))
    sisa = extract_dom(BeautifulSoup(f"<body>{banyak}</body>", "lxml"))
    check("penolakan tidak membuka kuota bagi kartu di bawahnya",
          len(sisa) == 0, f"-> {[p.name for p in sisa]}")


def test_skrip_cadangan() -> None:
    """Rencana cadangan kalau GitHub Actions berhenti (18/09/2026).

    Ketentuan GitHub melarang, khusus runner GitHub, "any other activity
    unrelated to the production, testing, deployment, or publication of the
    software project associated with the repository". Pengambil harga harian
    ada di wilayah abu-abu. Kalau workflow dihentikan, arsipnya tidak boleh
    ikut berhenti — satu hari yang hilang tidak bisa dibeli kembali.

    Yang dikunci di sini bukan gaya penulisan skripnya, melainkan tiga syarat
    yang kalau hilang membuat skrip itu berbahaya:
      1. `git pull --rebase` DULU — tanpa itu mesin cadangan tidak tahu
         GitHub Actions sudah mengambil hari ini, dan halaman yang sama
         diambil dua kali sehari (melanggar §9);
      2. arsip di-commit SEBELUM halaman publik dibangun;
      3. tidak pernah memaksa: tidak ada `--force` di mana pun.
    """
    print("\n19. skrip cadangan di luar GitHub Actions")
    import subprocess

    skrip = ROOT / "scripts" / "run_anywhere.sh"
    check("skrip cadangan ada", skrip.exists(), f"-> {skrip}")
    if not skrip.exists():
        return
    isi = skrip.read_text(encoding="utf-8")
    # Pemeriksaan sintaks hanya di mesin POSIX yang punya bash. Di Windows
    # `bash` bisa tidak ada (FileNotFoundError menjatuhkan SELURUH uji —
    # terjadi 21/09/2026 di laptop pemilik) atau berupa peluncur WSL yang
    # tidak mengerti jalur C:\... sehingga menghasilkan GAGAL palsu. Tidak
    # dihitung lolos diam-diam: dicetak jelas sebagai DILEWATI. Workflow
    # test.yml berjalan di ubuntu, jadi di sana pemeriksaan ini tetap wajib.
    bash = shutil.which("bash") if os.name != "nt" else None
    if bash is None:
        print("  DILEWATI pemeriksaan sintaks bash (bash tidak tersedia di "
              "mesin ini; tetap diperiksa di GitHub Actions)")
    else:
        hasil = subprocess.run([bash, "-n", str(skrip)], capture_output=True,
                               text=True)
        check("skrip lolos pemeriksaan sintaks bash", hasil.returncode == 0,
              f"-> {hasil.stderr[:200]}")
    i_pull = isi.find("git pull --rebase")
    i_ambil = isi.find("collector.run")
    i_simpan = isi.find("push_snapshot.py")
    i_situs = isi.find("build_site.py")
    check("menarik arsip terbaru SEBELUM mengambil (penjaga sekali-sehari)",
          0 < i_pull < i_ambil, f"-> pull={i_pull} ambil={i_ambil}")
    check("arsip disimpan SEBELUM halaman publik dibangun",
          0 < i_simpan < i_situs, f"-> simpan={i_simpan} situs={i_situs}")
    check("tidak pernah memaksa push", "--force" not in isi)
    check("tidak pernah melewati penjaga sekali-sehari",
          "--force" not in isi and "collector.run --force" not in isi)
    check("bisa diuji tanpa menyentuh situs vendor",
          "APT_TARGETS_FILE" in isi and "APT_SKIP_PUSH" in isi)


def test_kartu_grid_div_26_09() -> None:
    """Tabel harga yang dibuat dari <div> juga bukan paket (26/09/2026).

    Nebius 23/09 mencatat "NVIDIA GPU Instances $4.30 -> $7.85 (+82%)".
    Tidak ada harga yang bergerak: vendor MENGHAPUS kolom "Preemptible",
    sehingga angka pertama baris teratas berpindah ke kolom on-demand — yang
    nilainya sudah $7.85 sejak kemarin. Kartu itu judul blok tabel, persis
    keluarga fireworks 01/09, 16/09, 18/09, dan ini kejadian KEEMPAT.

    Pemeriksaan 18/09 tidak menangkapnya karena halaman Nebius memakai
    grid <div> — NOL elemen <table> di seluruh halaman. Jadi penanda
    strukturnya diperluas: wadah dengan >= 4 anak langsung yang seragam
    (ragam tag+kelas <= 2) dan mayoritasnya memuat harga adalah tabel, apa
    pun nama tagnya. Kartu yang harganya HANYA ada di dalam wadah seperti itu
    bukan paket.

    A/B pada 791 arsip mentah yang sama persis: 0 nilai berubah, 0 paket baru,
    112 kejadian hilang di 13 situs — semuanya judul bagian ("Dispute
    prevention", "Card readers", "Infrastructure", "Cost Breakdown") atau
    baris tabel model (v0 Mini/Pro/Max). Murni mengurangi, jadi
    PARSER_VERSION tidak perlu naik.
    """
    print("\n20. kartu judul blok tabel berbasis <div>")
    from bs4 import BeautifulSoup

    from collector.extract import extract_dom

    # Bentuk halaman Nebius: judul + grid <div> seragam berisi harga.
    baris = "".join(
        f'<div class="row"><div>NVIDIA X{i}</div><div>$%.2f</div>'
        f'<div>$%.2f</div></div>' % (4.30 + i, 7.85 + i) for i in range(5))
    html = f"""
    <body>
      <div class="block">
        <h2>NVIDIA GPU Instances</h2>
        <div class="body">{baris}</div>
      </div>
      <div class="card">
        <h3>Pro</h3>
        <p>$20 / month</p>
        <div class="body">
          <div class="row"><div>Seat</div><div>$5</div><div>$6</div></div>
          <div class="row"><div>Seat</div><div>$5</div><div>$6</div></div>
          <div class="row"><div>Seat</div><div>$5</div><div>$6</div></div>
          <div class="row"><div>Seat</div><div>$5</div><div>$6</div></div>
        </div>
      </div>
    </body>"""
    plans = extract_dom(BeautifulSoup(html, "lxml"))
    nama = [p.name for p in plans]
    check("judul blok grid <div> TIDAK jadi paket",
          "NVIDIA GPU Instances" not in nama, f"-> {nama}")
    check("paket yang harganya di LUAR grid tetap terbaca",
          "Pro" in nama, f"-> {nama}")
    harga = {p.name: p.amount for p in plans}
    check("harga paket sungguhan tidak ikut berubah",
          harga.get("Pro") == 20.0, f"-> {harga}")

    # Kuota: kartu yang ditolak tetap menghabiskan jatahnya (pelajaran 18/09).
    banyak = "".join(
        f'<section><h2>Bagian {i}</h2><div class="b">'
        f'<div class="r"><div>a</div><div>${i}.00</div></div>'
        f'<div class="r"><div>b</div><div>${i}.10</div></div>'
        f'<div class="r"><div>c</div><div>${i}.20</div></div>'
        f'<div class="r"><div>d</div><div>${i}.30</div></div>'
        f'</div></section>' for i in range(30))
    sisa = extract_dom(BeautifulSoup(f"<body>{banyak}</body>", "lxml"))
    check("penolakan grid tidak membuka kuota bagi kartu di bawahnya",
          len(sisa) == 0, f"-> {[p.name for p in sisa]}")


def test_harga_coret_28_09() -> None:
    """Angka pembanding di slot harga bukan perubahan harga (28/09/2026).

    SonarSource memasang harga coret DI ATAS harga berlaku, lalu melepasnya,
    lalu memasangnya lagi:

      24/09  "$34"  -> "$68 $34"   tercatat +100% dan +50%
      26/09  "$68 $34" -> "$34"    tercatat -50% dan -33%
      27/09  "$34"  -> "$68 $34"   tercatat +100% dan +50%

    Enam peristiwa palsu dalam empat hari dari satu sebab, dan harga
    sesungguhnya tidak pernah bergerak: tetap $34 dan $20 sejak 19/09.
    Menebak angka mana yang benar sudah diukur dan DITOLAK (§27: 220 kejadian
    di 12 situs, sebagian besar sel tabel dan pasangan bulanan/tahunan).

    Yang dilakukan di sini lebih kecil dan lebih aman: rekaman menyimpan
    angka lain yang berdiri di SLOT yang sama, dan pembanding menolak
    menyebut "harga berubah" kalau angka hari ini sudah berdiri di slot
    kemarin, atau angka kemarin masih berdiri di slot hari ini. Angka yang
    ditampilkan tidak diubah sedikit pun.

    Syarat "satu slot" sengaja ketat: di antara dua angka tidak boleh ada
    huruf. Tanpa syarat itu, baris Vast.ai "from $0.40 /hr median $0.67/hr"
    ikut tertelan dan 13 pergerakan GPU yang NYATA hilang (terukur 28/09).
    """
    print("\n21. harga coret di slot yang sama")
    from collector.diff import diff_plans
    from collector.extract import harga_satu_slot

    check("harga coret masuk satu slot",
          harga_satu_slot("Starts at $68 $34 monthly") == [68.0, 34.0],
          f"-> {harga_satu_slot('Starts at $68 $34 monthly')}")
    # Dua METRIK berbeda dipisahkan kata -> bukan satu slot.
    vast = harga_satu_slot("from $0.40 /hr median $0.67/hr")
    check("dua metrik yang dipisah kata TIDAK jadi satu slot",
          vast == [0.40], f"-> {vast}")

    kemarin = [{"name": "SonarQube", "price_raw": "$34", "amount": 34.0,
                "slot_prices": [34.0]}]
    hari_ini = [{"name": "SonarQube", "price_raw": "$68", "amount": 68.0,
                 "slot_prices": [68.0, 34.0]}]
    jenis = [e["type"] for e in diff_plans(kemarin, hari_ini)]
    check("harga coret dipasang -> BUKAN perubahan harga",
          "price_changed" not in jenis and "price_display_changed" in jenis,
          f"-> {jenis}")
    jenis = [e["type"] for e in diff_plans(hari_ini, kemarin)]
    check("harga coret dilepas -> BUKAN perubahan harga",
          "price_changed" not in jenis and "price_display_changed" in jenis,
          f"-> {jenis}")

    # Pergerakan sungguhan tetap tercatat, termasuk kalau slotnya memang
    # berisi satu angka saja (bentuk paling umum).
    naik = diff_plans(
        [{"name": "Pro", "price_raw": "$20", "amount": 20.0, "slot_prices": [20.0]}],
        [{"name": "Pro", "price_raw": "$25", "amount": 25.0, "slot_prices": [25.0]}])
    check("kenaikan harga sungguhan TETAP tercatat",
          [e["type"] for e in naik] == ["price_changed"], f"-> {naik}")

    # Rekaman lama tidak punya slot_prices sama sekali: perilakunya harus
    # persis seperti sebelum perubahan ini — tidak ada hari lama yang
    # diklasifikasi ulang.
    lama = diff_plans(
        [{"name": "Pro", "price_raw": "$34", "amount": 34.0}],
        [{"name": "Pro", "price_raw": "$68", "amount": 68.0}])
    check("rekaman tanpa slot_prices tidak berubah perilakunya",
          [e["type"] for e in lama] == ["price_changed"], f"-> {lama}")


def test_mata_uang_beda_29_09() -> None:
    """Harga dalam mata uang berbeda tidak bisa dibandingkan (29/09/2026).

    Slot pagi dilewatkan GitHub dua hari, dan run 29/09 akhirnya jalan pukul
    07:12 UTC — dari wilayah runner yang berbeda. Vendor pun menyajikan harga
    lokal:

      stripe   "$59.00" -> "A$79.00"   (5 baris)
      shopify  "$29"    -> "CA$37"     (5 baris)

    Sepuluh "kenaikan harga" dalam satu hari, padahal tidak ada vendor yang
    mengubah tarif — yang berpindah adalah NEGARA pembacanya. Membandingkan
    dolar Amerika dengan dolar Australia/Kanada tidak punya arti.

    Diukur di seluruh arsip sebelum diterapkan: dari 383 peristiwa
    `price_changed` yang pernah tercatat, hanya 10 yang mata uangnya berbeda —
    seluruhnya dari hari itu, seluruhnya palsu. **Nol** peristiwa nyata hilang.

    Aturan §10.7 yang lama tetap berlaku dan tidak boleh bertabrakan: mata uang
    yang berubah dari diketahui menjadi TIDAK diketahui adalah celah pembacaan,
    bukan peristiwa — itu sebabnya syaratnya "kedua sisi tahu mata uangnya".
    """
    print("\n22. mata uang berbeda bukan perubahan harga")
    from collector.diff import diff_plans

    kemarin = [{"name": "Basic", "price_raw": "$29", "amount": 29.0,
                "currency": "USD"}]
    hari_ini = [{"name": "Basic", "price_raw": "A$37", "amount": 37.0,
                 "currency": "AUD"}]
    jenis = [e["type"] for e in diff_plans(kemarin, hari_ini)]
    check("mata uang berbeda -> BUKAN perubahan harga",
          "price_changed" not in jenis and "currency_changed" in jenis,
          f"-> {jenis}")
    balik = [e["type"] for e in diff_plans(hari_ini, kemarin)]
    check("arah sebaliknya juga bukan perubahan harga",
          "price_changed" not in balik, f"-> {balik}")

    ev = [e for e in diff_plans(kemarin, hari_ini)
          if e["type"] == "currency_changed"][0]
    check("catatan mata uang membawa kedua angkanya untuk diperiksa manusia",
          ev.get("from_amount") == 29.0 and ev.get("to_amount") == 37.0,
          f"-> {ev}")

    naik = diff_plans(
        [{"name": "Pro", "price_raw": "$20", "amount": 20.0, "currency": "USD"}],
        [{"name": "Pro", "price_raw": "$25", "amount": 25.0, "currency": "USD"}])
    check("kenaikan harga dalam mata uang yang sama TETAP tercatat",
          [e["type"] for e in naik] == ["price_changed"], f"-> {naik}")

    # §10.7: diketahui -> tidak diketahui bukan peristiwa mata uang.
    kabur = diff_plans(
        [{"name": "Free", "price_raw": "0", "amount": 0.0, "currency": "USD"}],
        [{"name": "Free", "price_raw": "Free", "amount": 0.0, "currency": None}])
    check("mata uang jadi tidak diketahui tidak melahirkan peristiwa",
          not kabur, f"-> {kabur}")


def test_pindah_mata_uang_halaman_03_10() -> None:
    """Halaman yang berpindah mata uang tidak melahirkan perubahan harga (03/10/2026).

    Lanjutan kasus 29/09. Penjaga mata uang per-paket menangkap Stripe dan
    sebagian Shopify karena simbolnya ikut berubah ($ -> A$/CA$). Tapi monday
    dan dua baris Shopify menuliskan harga Kanada dengan "$" POLOS:

      29/09  monday Basic   $9   -> $130   (halaman menyebut "8.75 CAD")
      30/09  monday Basic   $130 -> $9     (kembali ke wilayah Amerika)

    Mata uang per-paket terbaca USD di kedua sisi, jadi tidak ada yang bisa
    dilihat pembanding — kecuali satu hal: halamannya sendiri menyebut "CAD"
    pada hari itu dan tidak menyebutnya pada hari lainnya.

    Rekaman karena itu menyimpan `currency_hints`: kode ISO 4217 dan awalan
    simbol yang DISEBUT halaman. Kalau mata uang ASING muncul atau hilang
    antara dua hari, peristiwa harga hari itu dicatat `locale_changed` —
    bukan `price_changed`.

    Diukur di SELURUH arsip sebelum diterapkan: dari 57 pasangan hari yang
    memuat price_changed, aturan ini menurunkan 10 peristiwa di 4 pasangan
    (monday 29/09 & 30/09, shopify 29/09 & 30/09) — semuanya sudah terbukti
    palsu. Airbyte, Postman, CodeRabbit, DeepInfra, Fly.io dan fal.ai tetap
    dihitung. Nol peristiwa nyata hilang.
    """
    print("\n23. halaman berpindah mata uang")
    from collector.diff import compare
    from collector.normalize import petunjuk_mata_uang

    check("kode ISO terbaca sebagai petunjuk",
          petunjuk_mata_uang("Basic $9 /seat 8.75 CAD per month") == ["CAD"],
          f"-> {petunjuk_mata_uang('Basic $9 /seat 8.75 CAD per month')}")
    check("awalan simbol terbaca sebagai petunjuk",
          "CA$" in petunjuk_mata_uang("Basic CA$37 /mo"),
          f"-> {petunjuk_mata_uang('Basic CA$37 /mo')}")
    # "CA$" tidak boleh membuat "A$" ikut terhitung dua kali, dan kata biasa
    # yang kebetulan memuat huruf besar tidak boleh jadi mata uang.
    check("kata biasa tidak dianggap mata uang",
          petunjuk_mata_uang("USED CARS AND MORE") == [],
          f"-> {petunjuk_mata_uang('USED CARS AND MORE')}")

    kemarin = {"content_hash": "a", "text_bytes": 9999,
               "currency_hints": ["CAD"],
               "plans": [{"name": "Basic", "amount": 130.0,
                          "currency": "USD", "price_raw": "$130"}]}
    hari_ini = {"content_hash": "b", "text_bytes": 9999,
                "currency_hints": [],
                "plans": [{"name": "Basic", "amount": 9.0,
                           "currency": "USD", "price_raw": "$9"}]}
    jenis = [e["type"] for e in compare(kemarin, hari_ini, "teks")["plan_events"]]
    check("mata uang asing hilang -> BUKAN perubahan harga",
          "price_changed" not in jenis and "locale_changed" in jenis,
          f"-> {jenis}")
    balik = [e["type"] for e in compare(hari_ini, kemarin, "teks")["plan_events"]]
    check("arah sebaliknya juga bukan perubahan harga",
          "price_changed" not in balik, f"-> {balik}")

    # Halaman yang mata uangnya TETAP: perubahan harga sungguhan tetap tercatat.
    a = dict(kemarin, currency_hints=["USD"])
    b = dict(hari_ini, currency_hints=["USD"])
    tetap = [e["type"] for e in compare(a, b, "teks")["plan_events"]]
    check("halaman yang mata uangnya tetap: perubahan harga TETAP tercatat",
          "price_changed" in tetap, f"-> {tetap}")

    # Rekaman lama tanpa currency_hints berperilaku persis seperti sebelumnya.
    lama_a = {k: v for k, v in kemarin.items() if k != "currency_hints"}
    lama_b = {k: v for k, v in hari_ini.items() if k != "currency_hints"}
    lama = [e["type"] for e in compare(lama_a, lama_b, "teks")["plan_events"]]
    check("rekaman tanpa currency_hints tidak berubah perilakunya",
          "price_changed" in lama, f"-> {lama}")


def test_satuan_lebih_lengkap_05_10() -> None:
    """Satuan yang tertulis di halaman akhirnya terbaca (05/10/2026).

    471 dari 934 baris paket tampil "not stated" di halaman publik — separuh
    tabel tidak memberi tahu pembaca harga itu per apa. Padahal halamannya
    menulis satuannya dengan jelas; kosakata pembaca yang belum memuatnya.

    Dua label lama bahkan SALAH, dan itu lebih buruk daripada kosong:

      replicate   "$0.001525/sec | $5.49/hr"   -> dulu dilabeli "per hour"
      cockroachdb "$0.092 per vCPU-hour*"      -> dulu dilabeli "per month"
                  (terambil dari "≈ $203/mo" di kalimat berikutnya)

    Satuan WAKTU dicari lebih dulu dan terpisah dari satuan non-waktu, supaya
    kartu yang memuat keduanya ("$20 /month ... $0.10 /GB") tetap memakai
    satuan waktunya.

    A/B pada 985 arsip mentah: **0 harga berubah, 0 paket muncul, 0 paket
    hilang**, 345 satuan yang tadinya kosong terisi, dan 29 label yang salah
    diperbaiki (24 replicate, 5 cockroachdb) — ketiganya diperiksa ke teks
    arsip dan yang baru terbukti benar. Angka tidak berubah sama sekali, jadi
    PARSER_VERSION tetap 4.
    """
    print("\n24. satuan harga lebih lengkap")
    from collector.extract import parse_period

    kasus = [
        ("Pro $20 / month", "month"),
        ("Nova-3 $0.0077 /min", "minute"),
        ("gpt-realtime $0.06 /minute", "minute"),
        ("$0.00005 / second", "second"),
        ("gpu-h100 $0.001525/sec $5.49/hr", "second"),
        ("Lambda $2.99 per GPU-hour", "gpu-hour"),
        ("Standard $0.092 per vCPU-hour*", "vcpu-hour"),
        ("storage $0.023 /GB", "GB"),
        ("Stripe $0.05 per invoice", "invoice"),
        ("Enterprise contact us", None),
    ]
    for teks, harap in kasus:
        check(f"satuan terbaca: {teks[:34]!r}", parse_period(teks) == harap,
              f"-> {parse_period(teks)}")

    # Satuan waktu menang atas satuan non-waktu di kartu yang memuat keduanya.
    check("satuan waktu diutamakan atas satuan non-waktu",
          parse_period("Team $20 /month and $0.10 /GB extra") == "month",
          f"-> {parse_period('Team $20 /month and $0.10 /GB extra')}")

    # Yang tidak tertulis TETAP kosong — tidak pernah ditebak (§11.7).
    check("satuan yang tidak tertulis tidak ditebak",
          parse_period("Business $99 contact sales") is None,
          f"-> {parse_period('Business $99 contact sales')}")

    # Halaman publik menampilkannya sebagai kalimat, bukan kata mentah.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "bs_label", ROOT / "scripts" / "build_site.py")
    bs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bs)
    check("label publik untuk satuan baru terbaca manusia",
          bs.periode_label("vcpu-hour") == "per vCPU-hour"
          and bs.periode_label("minute") == "per minute"
          and bs.periode_label("GB") == "per GB",
          f"-> {bs.periode_label('vcpu-hour')}, {bs.periode_label('minute')}")
    check("satuan yang kosong tetap ditandai jujur",
          bs.periode_label(None) == "not stated", f"-> {bs.periode_label(None)}")


def test_satuan_beda_08_10() -> None:
    """Harga dengan SATUAN berbeda tidak bisa dibandingkan (08/10/2026).

    Pelengkap penjaga mata uang (29/09) dan penjaga halaman berpindah wilayah
    (03/10). Tiga kasus nyata yang pernah tercatat sebagai perubahan harga:

      1Password 06/10  "$24.95 — includes 10 members / month"
                       -> "$2.49 / user per month"      tercatat -90%
      OpenRouter 19/09 "$0.18 / hour" -> "$0.00005 / second"  tercatat -99,97%
                       (0.00005 x 3600 = 0.18 — angka yang sama persis)
      CockroachDB 16/09 "$0.18 per vCPU-hour" -> "$400 kredit promosi"

    Ketiganya harus dikoreksi tangan. Penjaga ini baru mungkin SETELAH
    kosakata satuan diperluas 05/10 — sebelumnya kedua sisi sama-sama kosong
    dan tidak ada yang bisa dilihat pembanding.

    Diukur pada SELURUH arsip sebelum diterapkan: dari **442** peristiwa
    `price_changed` di semua pasangan hari, hanya **3** yang satuannya berbeda
    — tepat ketiga kasus di atas, semuanya sudah terbukti palsu. Peristiwa
    nyata tetap utuh: Airbyte, Postman, CodeRabbit, DeepInfra, Fly.io, fal.ai.
    **Nol peristiwa nyata hilang.**

    Satu sisi yang satuannya TIDAK diketahui bukan alasan menolak
    perbandingan — itu celah pembacaan, bukan perpindahan dasar tagihan.
    Aturannya sengaja mensyaratkan KEDUA sisi tahu satuannya, sejalan dengan
    §10.7 untuk mata uang.
    """
    print("\n25. satuan berbeda bukan perubahan harga")
    from collector.diff import diff_plans

    def jenis(a, b):
        return [e["type"] for e in diff_plans(a, b)]

    def paket(nama, raw, amount, period, currency="USD"):
        return [{"name": nama, "price_raw": raw, "amount": amount,
                 "currency": currency, "period": period}]

    kasus = jenis(paket("Teams Starter Pack", "$24.95", 24.95, "month"),
                  paket("Teams Starter Pack", "$2.49", 2.49, "user"))
    check("per-paket -> per-pengguna BUKAN perubahan harga",
          "price_changed" not in kasus and "period_changed" in kasus,
          f"-> {kasus}")

    jam = jenis(paket("Muse Voice Transcribe", "$0.18", 0.18, "hour"),
                paket("Muse Voice Transcribe", "$0.00005", 0.00005, "second"))
    check("per-jam -> per-detik BUKAN perubahan harga",
          "price_changed" not in jam, f"-> {jam}")

    balik = jenis(paket("Teams Starter Pack", "$2.49", 2.49, "user"),
                  paket("Teams Starter Pack", "$24.95", 24.95, "month"))
    check("arah sebaliknya juga bukan perubahan harga",
          "price_changed" not in balik, f"-> {balik}")

    ev = [e for e in diff_plans(paket("Teams Starter Pack", "$24.95", 24.95, "month"),
                                paket("Teams Starter Pack", "$2.49", 2.49, "user"))
          if e["type"] == "period_changed"][0]
    check("catatan satuan membawa kedua angkanya untuk diperiksa manusia",
          ev.get("from_amount") == 24.95 and ev.get("to_amount") == 2.49,
          f"-> {ev}")

    naik = jenis(paket("Business", "$20", 20.0, "month"),
                 paket("Business", "$25", 25.0, "month"))
    check("kenaikan harga pada satuan yang SAMA tetap tercatat",
          naik == ["price_changed"], f"-> {naik}")

    kosong = jenis(paket("Business", "$5", 5.0, None),
                   paket("Business", "$7", 7.0, "month"))
    check("satuan yang belum terbaca di satu sisi tidak membungkam sinyal",
          "price_changed" in kosong, f"-> {kosong}")


def test_nama_paket_ganda_16_10() -> None:
    """Satu nama dipakai banyak paket dengan harga berbeda (16/10/2026).

    RunPod 16/10 tercatat naik 212% (Community Cloud $0.16 -> $0.50) dan 155%
    (Secure Cloud $0.27 -> $0.69). Tidak ada tarif yang bergerak: halaman
    RunPod memuat satu kartu per GPU dan tiap kartu mengulang dua label yang
    sama. Ekstraktor menghasilkan 20 paket bernama "Community Cloud" dengan 20
    harga berbeda; `_plan_index` memakai yang PERTAMA, jadi begitu urutan
    kartu bergeser, "harganya" ikut melompat.

    Keluarga yang sama, terbukti dari arsip:
      Warp 07/10  halaman memuat kolom bulanan DAN tahunan: Build [20, 18],
                  Business [50, 45], Max [200, 180] -> tercatat turun 10%
                  serempak (sudah dikoreksi tangan 07/10)
      Postman     "Postman AI" muncul TIGA kali tiap hari
                  29/08 [0.04, 0.05, 0.04] -> 11/09 [0.05, 0.04, 0.035]
      monday 29-30/09  Basic/Standard/Pro masing-masing dua angka

    Diukur dengan memutar ulang SELURUH arsip mentah (1251 berkas, 140 situs)
    sebelum dan sesudah penjaga dipasang: 1397 peristiwa paket di kedua sisi,
    **14 berubah label dan NOL nilai harga baru muncul**. Dari 547 peristiwa
    `price_changed`, 8 berpindah ke `plan_name_ambiguous` — runpod (2),
    warp (3), postman (1), mistral (1), together-ai (1) — dan semuanya sudah
    terbukti palsu satu per satu dari arsip mentah. Peristiwa nyata tetap
    utuh: CodeRabbit, DeepInfra, Airbyte, Fly.io, fal.ai, Intercom, Nebius,
    ClickUp, Jira, Confluence. **Nol peristiwa nyata hilang.**

    Syaratnya sengaja sempit: nama berulang dengan harga IDENTIK TIDAK
    disaring, karena siapa pun yang dipilih hasilnya sama.
    """
    print("\n27. nama paket ganda tidak bisa dipasangkan")
    from collector.diff import diff_plans

    def jenis(a, b):
        return [e["type"] for e in diff_plans(a, b)]

    def paket(nama, raw, amount):
        return {"name": nama, "price_raw": raw, "amount": amount,
                "currency": "USD"}

    # RunPod: label yang sama di tiap kartu GPU, urutan kartunya bergeser.
    kemarin = [paket("RTX A5000 GPU on Runpod", "0.16", 0.16),
               paket("Community Cloud", "0.16", 0.16),
               paket("RTX 4090 GPU on Runpod", "0.34", 0.34),
               paket("Community Cloud", "0.34", 0.34)]
    hari_ini = [paket("Pro 6000 MIG 24GB GPU on Runpod", "0.50", 0.50),
                paket("Community Cloud", "0.50", 0.50),
                paket("RTX A5000 GPU on Runpod", "0.16", 0.16),
                paket("Community Cloud", "0.16", 0.16)]
    hasil = jenis(kemarin, hari_ini)
    check("nama ganda berharga beda -> BUKAN perubahan harga",
          "price_changed" not in hasil and "plan_name_ambiguous" in hasil,
          f"-> {hasil}")

    # Warp: kolom bulanan dan tahunan sama-sama terbaca.
    warp_lama = [paket("Build", "$20", 20.0), paket("Build", "$18", 18.0)]
    warp_baru = [paket("Build", "$18", 18.0)]
    hasil = jenis(warp_lama, warp_baru)
    check("kolom tahunan hilang -> bukan penurunan harga",
          "price_changed" not in hasil, f"-> {hasil}")
    check("arah sebaliknya juga tertahan",
          "price_changed" not in jenis(warp_baru, warp_lama),
          f"-> {jenis(warp_baru, warp_lama)}")

    # Penjaga TIDAK boleh membungkam halaman yang namanya tunggal.
    naik = jenis([paket("Core", "$ 8", 8.0)], [paket("Core", "$ 9", 9.0)])
    check("kenaikan nyata pada nama tunggal tetap tercatat",
          naik == ["price_changed"], f"-> {naik}")

    # Nama berulang dengan harga IDENTIK bukan ambiguitas.
    kembar_lama = [paket("Pro", "$10", 10.0), paket("Pro", "$10", 10.0)]
    kembar_baru = [paket("Pro", "$12", 12.0), paket("Pro", "$12", 12.0)]
    hasil = jenis(kembar_lama, kembar_baru)
    check("nama kembar berharga SAMA tidak membungkam sinyal",
          hasil == ["price_changed"], f"-> {hasil}")

    # Catatannya membawa kedua angka supaya manusia bisa memeriksanya.
    # Sengaja tidak memakai [0] langsung: kalau penjaganya dilepas, tes ini
    # harus MELAPOR gagal, bukan menjatuhkan seluruh rangkaian dengan galat.
    amb = [e for e in diff_plans(kemarin, hari_ini)
           if e["type"] == "plan_name_ambiguous"]
    check("catatan nama ganda membawa kedua angkanya",
          bool(amb) and amb[0]["from"]["amount"] == 0.16
          and amb[0]["to"]["amount"] == 0.50,
          f"-> {amb}")


def test_workflow_tarik_sebelum_ambil_26_11() -> None:
    """Workflow utama harus menarik arsip terbaru SEBELUM mengambil (26/11/2026).

    17/11/2026 ke-132 halaman vendor diambil DUA kali: dua run terjadwal
    diantrekan berdekatan, run kedua memakai checkout lama (tanpa catatan
    run hari itu), dan penjaga sekali-per-hari tidak melihat apa-apa.
    Halaman publik berjanji "one request per page per day, never more".

    Skrip cadangan sudah memegang aturan ini (lihat test_skrip_cadangan);
    jalur utamanya belum. Pemeriksaan ini mengunci urutan langkahnya, dan
    memastikan langkah tarik itu tidak bisa menggagalkan run seharian.
    """
    print("\n33. workflow menarik arsip terbaru sebelum mengambil")
    wf = (ROOT / ".github" / "workflows" / "collect.yml").read_text(encoding="utf-8")
    i_tarik = wf.find("git merge --ff-only")
    i_ambil = wf.find("python -m collector.run")
    i_simpan = wf.find("push_snapshot.py")
    check("menarik arsip terbaru SEBELUM mengambil (penjaga sekali-sehari)",
          0 < i_tarik < i_ambil, f"-> tarik={i_tarik} ambil={i_ambil}")
    check("arsip tetap disimpan SESUDAH mengambil",
          0 < i_ambil < i_simpan, f"-> ambil={i_ambil} simpan={i_simpan}")
    blok = wf[wf.rfind("- name:", 0, i_tarik):i_ambil]
    check("gagal menarik TIDAK menggagalkan run (hari tidak boleh hilang)",
          "::warning::" in blok and "exit 1" not in blok,
          "-> langkah tarik bisa menjatuhkan seluruh run")
    check("run tetap tidak pernah berjalan bersamaan",
          "concurrency:" in wf and "cancel-in-progress: false" in wf)
    check("workflow tidak pernah memaksa push", "push --force" not in wf
          and "push -f" not in wf)


def test_judul_kalkulator_07_12() -> None:
    """Judul kalkulator biaya bukan nama paket (07/12/2026).

    CockroachDB "Estimate your cost" tercatat $0.023 -> $400 (02/12),
    $400 -> $0.023 (04/12), $0.023 -> $400 (06/12): halamannya bergantian dua
    tata letak, dan angka terdekat judul kalkulator ikut berganti. Sapuan
    changes.jsonl: 6 vendor, 11 peristiwa, 5 catatan price_change palsu yang
    harus dikoreksi tangan (juga langchain 02/10 dan clickhouse 30/09).
    """
    print("\n35. judul kalkulator bukan paket")
    from collector.extract import _plausible_plan_name as ok

    for bad in ["Estimate your cost", "Estimate your monthly cost",
                "Estimate your monthly usage", "Estimate your bill",
                "Calculate your Requirement", "Estimated total"]:
        check(f"tolak judul kalkulator: {bad!r}", not ok(bad))
    for good in ["Pro", "Standard", "Mission Critical", "Estimator Pro",
                 "Enterprise", "Pay as you go"]:
        check(f"nama paket sah tetap lolos: {good!r}", ok(good))

    def paket(isi_kalkulator: str) -> dict:
        kartu = ('<div class="plan-card" data-id="x"><h3 class="plan-title">'
                 'Estimate your cost</h3><p class="plan-note">Usage Calculator</p>'
                 '<p class="price">' + isi_kalkulator +
                 '<span>/month</span></p><ul><li>Drag the sliders</li></ul></div>')
        html = render("cards.html").replace("</section>", kartu + "</section>", 1)
        p = normalize.process(html)
        s = extract.extract("acme", p["soup"], html)
        return {x["name"]: x.get("price") for x in s["plans"]}

    a, b = paket("$0.023"), paket("$400")
    check("kalkulator tidak terbaca sebagai paket",
          "Estimate your cost" not in a and "Estimate your cost" not in b,
          f"-> {sorted(a)}")
    # Ditolak UTUH: teks lain di kartu kalkulator ("Usage Calculator") tidak
    # boleh dipungut sebagai nama pengganti — uji ulang arsip 07/12 menemukan
    # "Copy markdown" (cockroachdb) lahir persis dengan cara itu.
    check("kartu kalkulator ditolak utuh, tanpa nama pengganti",
          set(a) == {"Hobby", "Pro", "Business"}, f"-> {sorted(a)}")
    check("isi kalkulator berganti -> paketnya tidak berubah", a == b,
          f"-> {a} vs {b}")


class _HandlerBr(http.server.BaseHTTPRequestHandler):
    """Server yang mengirim br TANPA diminta — meniru grafana.com 07-13/12."""
    isi: bytes = b""
    accept_encoding: list = []

    def log_message(self, *a):  # senyapkan
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/robots.txt":
            body, enc = b"User-agent: *\nAllow: /\n", None
        else:
            type(self).accept_encoding.append(self.headers.get("Accept-Encoding"))
            body, enc = type(self).isi, "br"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if enc:
            self.send_header("Content-Encoding", enc)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_brotli_dan_arsip_14_12() -> None:
    """Dua perbaikan 14/12/2026.

    1. grafana.com mengirim Content-Encoding: br walau tidak diminta. Penjaga
       04/12 menahannya (07, 11, 12, 13/12 tercatat "isi tak terbaca"), tapi
       hari-hari itu kosong. Paket `brotli` membuat httpx bisa membukanya;
       header Accept-Encoding dikunci supaya permintaan ke vendor lain tidak
       ikut berubah.
    2. HTML arsip mentah tidak pernah disamarkan — hanya teks dan JSON-LD.
    """
    import asyncio

    from collector.run import build_parser, main_async

    print("\n36. brotli tanpa diminta + penyamaran arsip mentah")
    try:
        import brotli
    except ImportError:
        check("paket brotli terpasang (pip install -r requirements.txt)", False,
              "-> tanpa brotli, jawaban br grafana tetap tak terbaca")
        return
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    check("brotli tercantum di requirements.txt", "brotli==" in req)

    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.TCPServer(("127.0.0.1", 0), _HandlerBr)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tf = _TMP / "targets-br.yaml"
    tf.write_text(
        "defaults:\n  render: static\n  currency: USD\n  enabled: true\n"
        "targets:\n"
        "  - slug: brotlik\n    name: Brotlik\n    vendor: Brotlik\n"
        "    category: observability\n"
        f"    url: http://127.0.0.1:{srv.server_address[1]}/pricing\n",
        encoding="utf-8")
    try:
        _HandlerBr.isi = brotli.compress(render("cards.html").encode("utf-8"))
        _HandlerBr.accept_encoding = []
        asyncio.run(main_async(build_parser().parse_args(
            ["--targets", str(tf), "--date", "2026-12-14", "--force",
             "--concurrency", "1"])))
        log = storage.load_run_log("2026-12-14") or {}
        e = {x["slug"]: x for x in log.get("targets", [])}.get("brotlik", {})
        check("jawaban br terbuka: paket terbaca, tidak ditandai tak terbaca",
              e.get("status") == "ok" and not e.get("unreadable")
              and (e.get("plans_count") or 0) >= 3,
              f"-> {e.get('status')} unreadable={e.get('unreadable')} "
              f"paket={e.get('plans_count')}")
        check("permintaan ke vendor TIDAK berubah: Accept-Encoding tetap 'gzip, deflate'",
              _HandlerBr.accept_encoding == ["gzip, deflate"],
              f"-> {_HandlerBr.accept_encoding}")
    finally:
        srv.shutdown()
        srv.server_close()

    # Dipecah supaya berkas tes ini sendiri tidak pernah cocok dengan pola
    # kredensial (lihat test_secret_redaction).
    token = "pscale_" + "pw_aBcD1234EfGh5678IjKl9012"
    html = ("<html><body><pre>postgresql://u:" + token + "@h/db</pre>"
            "<p>Scaler Pro $39/month</p></body></html>")
    arsip = normalize.process(html)["archive_html"]
    check("HTML arsip mentah disamarkan", token not in arsip
          and "<secret-redacted>" in arsip, "-> token tersimpan apa adanya")
    check("harga di arsip mentah tetap utuh", "$39" in arsip)


class _HandlerAlih(http.server.BaseHTTPRequestHandler):
    """Dua server kecil untuk menguji pengalihan antar-host. `peta` dikunci
    per port: {port: {jalur: (status, lokasi_atau_None, isi)}}."""
    peta: dict = {}
    hits: dict = {}

    def log_message(self, *a):  # senyapkan
        pass

    def do_GET(self):  # noqa: N802
        port = self.server.server_address[1]
        kunci = (port, self.path)
        type(self).hits[kunci] = type(self).hits.get(kunci, 0) + 1
        status, lokasi, isi = type(self).peta.get(port, {}).get(
            self.path, (404, None, "tidak ada"))
        body = isi.encode("utf-8")
        self.send_response(status)
        if lokasi:
            self.send_header("Location", lokasi)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_audit_menyeluruh_02_01_2027() -> None:
    """Temuan audit menyeluruh 02/01/2027, satu per satu.

    1. robots.txt hanya diperiksa untuk alamat di targets.yaml; tujuh target
       aktif dialihkan ke host lain yang robots.txt-nya tidak pernah dibaca.
    2. Satuan dibaca dari SELURUH kartu: Vercel "Blob $0.023 per GB ... 1 GB /
       month included" tampil "per month" di halaman publik.
    3. Hyperstack menulis satuannya "per hour", sehingga tarif per jamnya masuk
       tabel "unit not stated".
    4. brotli 1.2.0 (dipasang 14/12) punya celah kritis di dekodernya
       (PYSEC-2026-4322); kolektor membuka jawaban dari 130 situs pihak ketiga.
    5. Klaim halaman publik yang tidak bisa dibuktikan atau tidak benar.
    """
    import asyncio

    from collector import fetcher
    from collector.run import _refused_today, build_parser, main_async

    print("\n38. audit menyeluruh 02/01/2027")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site as b

    if not hasattr(fetcher, "_ambil_dengan_izin"):
        check("fetcher memeriksa robots.txt tujuan pengalihan", False,
              "-> kode lama")
        return

    # --- 1. pengalihan ---------------------------------------------------
    socketserver.TCPServer.allow_reuse_address = True
    sa = socketserver.TCPServer(("127.0.0.1", 0), _HandlerAlih)
    sb = socketserver.TCPServer(("127.0.0.1", 0), _HandlerAlih)
    for srv in (sa, sb):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    pa, pb = sa.server_address[1], sb.server_address[1]
    hal = render("cards.html")
    _HandlerAlih.hits = {}
    _HandlerAlih.peta = {
        pa: {"/robots.txt": (200, None, "User-agent: *\nDisallow: /rahasia/\n"),
             "/ke-b": (302, f"http://127.0.0.1:{pb}/pricing", ""),
             "/ke-b-terlarang": (301, f"http://127.0.0.1:{pb}/tutup/harga", ""),
             "/ke-rahasia": (302, "/rahasia/harga", ""),
             "/rahasia/harga": (200, None, hal),
             "/putar": (302, "/putar", "")},
        pb: {"/robots.txt": (200, None, "User-agent: *\nDisallow: /tutup/\n"),
             "/pricing": (200, None, hal),
             "/tutup/harga": (200, None, hal)},
    }
    tf = _TMP / "targets-alih.yaml"
    tf.write_text(
        "defaults:\n  render: static\n  currency: USD\n  enabled: true\n"
        "targets:\n" + "".join(
            f"  - slug: {slug}\n    name: {slug}\n    vendor: X\n"
            f"    category: dev-infra\n"
            f"    url: http://127.0.0.1:{pa}{jalur}\n"
            for slug, jalur in (("alih-boleh", "/ke-b"),
                                ("alih-larang", "/ke-b-terlarang"),
                                ("alih-rahasia", "/ke-rahasia"),
                                ("alih-putar", "/putar"))),
        encoding="utf-8")

    def jalan(paksa: bool) -> dict:
        argv = ["--targets", str(tf), "--date", "2027-01-02",
                "--concurrency", "2"] + (["--force"] if paksa else [])
        asyncio.run(main_async(build_parser().parse_args(argv)))
        log = storage.load_run_log("2027-01-02") or {}
        return {e["slug"]: e for e in log.get("targets", [])}

    asli_retry, asli_backoff = config.MAX_RETRIES, config.RETRY_BACKOFF
    config.MAX_RETRIES, config.RETRY_BACKOFF = 0, 0.0
    try:
        e = jalan(True)
        boleh = e.get("alih-boleh", {})
        check("pengalihan ke host yang mengizinkan: tetap diambil",
              boleh.get("status") == "ok" and (boleh.get("plans_count") or 0) >= 3,
              f"-> {boleh.get('status')} {boleh.get('reason')}")
        check("robots.txt host TUJUAN dibaca sebelum halamannya diminta",
              _HandlerAlih.hits.get((pb, "/robots.txt"), 0) >= 1)
        larang = e.get("alih-larang", {})
        check("pengalihan ke host yang robots.txt-nya melarang: ditolak",
              larang.get("status") == "robots_denied",
              f"-> {larang.get('status')}")
        check("halaman terlarang di host tujuan TIDAK pernah diminta",
              _HandlerAlih.hits.get((pb, "/tutup/harga"), 0) == 0,
              f"-> {_HandlerAlih.hits.get((pb, '/tutup/harga'))} permintaan")
        rahasia = e.get("alih-rahasia", {})
        check("pengalihan di host yang sama ke jalur terlarang: ditolak",
              rahasia.get("status") == "robots_denied"
              and _HandlerAlih.hits.get((pa, "/rahasia/harga"), 0) == 0,
              f"-> {rahasia.get('status')}")
        putar = e.get("alih-putar", {})
        check("lingkaran pengalihan berhenti, tidak menggantung run",
              putar.get("status") == "http_error"
              and _HandlerAlih.hits.get((pa, "/putar"), 0) <= fetcher.MAX_ALIH + 1,
              f"-> {putar.get('status')} {_HandlerAlih.hits.get((pa, '/putar'))}x")
        check("pengalihan yang ditolak / berputar tidak diulang slot berikutnya",
              _refused_today(larang) and _refused_today(rahasia)
              and _refused_today(putar))
        sebelum = dict(_HandlerAlih.hits)
        jalan(False)
        check("run cadangan: nol permintaan tambahan",
              _HandlerAlih.hits == sebelum,
              f"-> {sum(_HandlerAlih.hits.values()) - sum(sebelum.values())} tambahan")
        check("robots.txt yang gagal dibaca TETAP boleh dicoba lagi",
              not _refused_today({"status": "robots_denied",
                                  "reason": "robots.txt HTTP 503 -> tidak diambil"}))

        # robots.txt host TUJUAN sedang galat (503): halamannya tidak boleh
        # diminta, tetapi itu gangguan sementara — bukan larangan — jadi
        # tidak boleh mengunci target itu seharian.
        sc = socketserver.TCPServer(("127.0.0.1", 0), _HandlerAlih)
        threading.Thread(target=sc.serve_forever, daemon=True).start()
        pc = sc.server_address[1]
        _HandlerAlih.peta[pc] = {"/robots.txt": (503, None, ""),
                                 "/pricing": (200, None, hal)}
        _HandlerAlih.peta[pa]["/ke-c"] = (
            302, f"http://127.0.0.1:{pc}/pricing", "")

        async def satu() -> object:
            async with fetcher.make_client() as klien:
                gerbang = fetcher.HostGate()
                return await fetcher.fetch(
                    f"http://127.0.0.1:{pa}/ke-c", client=klien,
                    robots=fetcher.RobotsCache(klien, gerbang), gate=gerbang)

        try:
            hasil = asyncio.run(satu())
        finally:
            sc.shutdown()
            sc.server_close()
        check("robots.txt tujuan galat: halaman tidak diminta, boleh dicoba lagi",
              hasil.status == "robots_denied"
              and _HandlerAlih.hits.get((pc, "/pricing"), 0) == 0
              and not _refused_today({"status": hasil.status,
                                      "reason": hasil.reason}),
              f"-> {hasil.status} | {hasil.reason}")
    finally:
        config.MAX_RETRIES, config.RETRY_BACKOFF = asli_retry, asli_backoff
        for srv in (sa, sb):
            srv.shutdown()
            srv.server_close()

    # --- 2. satuan yang menempel pada harga ------------------------------
    dekat = extract.satuan_dekat
    for teks, harap in (
            ("Blob $0.023 per GB Custom 1 GB / month included", "GB"),
            ("ISR $0.40 per 1M Custom 200k / month included", None),
            ("SMS Starts at $0.0093 to send a message. Billed per month", None),
            ("Pro $20 /month billed annually", "month"),
            ("Team $29 $19 per seat/mo New customers save 35%", "seat"),
            ("Creator $11 first month Then $22 per month", None),
            ("CPU $0.128 / hour Memory $0.0106 per GB", "hour"),
            ("Enterprise Custom pricing", None),
            # Label satuan tepat SEBELUM harga (baris tabel).
            ("Speech to Text (ASR) Per hour of audio $0.116 $0.058", "hour"),
            ("Annual subscription (per agent/month) $19 $55 $115", "month"),
            # Kuota sebelum harga BUKAN satuan harganya: ada angka di antaranya.
            ("ISR Reads 1M / month included Starting at $0.40 per 1M", None),
            ("Basic $7 0.5 GB 1x-4x Always on 0.28 Dyno Units / Month", None),
            # Satuan sesudah harga tetap menang atas label di depannya.
            ("Storage per month $0.09 / GiB", "GB")):
        check(f"satuan dekat: {teks[:34]!r} -> {harap}", dekat(teks) == harap,
              f"-> {dekat(teks)}")

    kartu = ('<div class="plan-card" data-id="x"><h3 class="plan-title">Blob'
             '</h3><p class="price">$0.023 per GB</p><ul><li>1 GB / month '
             'included</li><li>Simple operations</li></ul></div>')
    html = render("cards.html").replace("</section>", kartu + "</section>", 1)
    proc = normalize.process(html)
    hasil = extract.extract("acme", proc["soup"], html)
    blob = [p for p in hasil["plans"] if p["name"] == "Blob"]
    check("kartu Blob: unit_near = GB",
          bool(blob) and blob[0].get("unit_near") == "GB",
          f"-> {blob[0].get('unit_near') if blob else 'kartu tak terbaca'}")
    rec = {"extractor": hasil["extractor"], "plans": hasil["plans"],
           "models": []}
    tampil = {r["item"]: r["satuan"] for r in b.harga_sekarang(rec)}
    check("halaman tool: Blob tampil 'per GB', bukan 'per month'",
          tampil.get("Blob") == "per GB", f"-> {tampil.get('Blob')}")
    check("paket bulanan biasa tetap 'per month'",
          tampil.get("Pro") == "per month", f"-> {tampil.get('Pro')}")
    lama = {"extractor": "dom", "models": [], "plans": [
        {"name": "Pro", "price_raw": "$20", "amount": 20.0, "period": "month"}]}
    check("rekaman lama tanpa unit_near tetap memakai period",
          b.harga_sekarang(lama)[0]["satuan"] == "per month")
    polos = [dict(p, unit_near=None) for p in hasil["plans"]]
    from collector.diff import _structured_key
    check("unit_near TIDAK ikut sidik jari pembanding (nol peristiwa baru)",
          _structured_key({"plans": hasil["plans"], "models": []})
          == _structured_key({"plans": polos, "models": []}))

    # --- 3. satuan data terstruktur -------------------------------------
    check("'per hour' / 'P1M' / 'p1y' dibakukan untuk tampilan",
          (b.kanon_satuan("per hour"), b.kanon_satuan("P1M"),
           b.kanon_satuan("p1y"), b.kanon_satuan("hour"),
           b.kanon_satuan(None)) == ("hour", "month", "year", "hour", None))
    check("satuan yang tidak dikenal ditampilkan apa adanya",
          b.periode_label(b.kanon_satuan("1,000 characters"))
          == "1,000 characters")
    ld = {"extractor": "jsonld", "models": [], "plans": [
        {"name": "H100", "price_raw": "2.70", "amount": 2.7,
         "currency": "USD", "period": "per hour", "unit_near": None}]}
    check("paket JSON-LD 'per hour' -> 'per hour' (bukan kosong)",
          b.harga_sekarang(ld)[0]["satuan"] == "per hour")

    class _T:
        slug, name, url, category, enabled = ("gpux", "GPU X", "https://x.test",
                                              b.GPU_CATEGORY, True)
    asli_muat = b.load_current
    try:
        b.load_current = lambda slug: {
            "extractor": "jsonld", "plans": [
                {"name": "NVIDIA H100", "price_raw": "2.70", "amount": 2.7,
                 "currency": "USD", "period": "per hour"},
                {"name": "NVIDIA L40", "price_raw": "0.95", "amount": 0.95,
                 "currency": "USD", "period": "per hour"}]}
        gerak = {("gpux", "nvidia h100"): {"date": "2026-12-10", "from": "3.00",
                                           "to": "2.50", "pct": -16.67,
                                           "to_amount": 2.5},
                 ("gpux", "nvidia l40"): {"date": "2027-01-01", "from": "0.80",
                                          "to": "0.95", "pct": 18.75,
                                          "to_amount": 0.95}}
        baris = {r["item"]: r for r in b.gpu_rows({"gpux": _T()}, gerak)}
    finally:
        b.load_current = asli_muat
    check("tarif 'per hour' masuk tabel per jam",
          all(r["periode"] == "hour" for r in baris.values()),
          f"-> {[r['periode'] for r in baris.values()]}")
    banyak = ([{"vendor": "Alfa", "item": f"a{i}"} for i in range(30)]
              + [{"vendor": "Zeta", "item": f"z{i}"} for i in range(5)])
    tampil_gpu, sisa_gpu = b.potong_per_penyedia(banyak, 20)
    check("satu penyedia tidak menghabiskan tabel GPU halaman utama",
          {r["vendor"] for r in tampil_gpu} == {"Alfa", "Zeta"}
          and len(tampil_gpu) + sisa_gpu == 35,
          f"-> {sorted({r['vendor'] for r in tampil_gpu})}")
    check("tabel tarif terkini tidak menyebut dirinya 'most recent'",
          "most recent" not in b.catatan_sisa(3, 10, terbaru=False)
          and "most recent" in b.catatan_sisa(3, 10))
    check("'last change' yang tidak berakhir di harga sekarang disembunyikan",
          baris["NVIDIA H100"]["gerak"] is None
          and baris["NVIDIA L40"]["gerak"] is not None)

    # --- 4. dependensi ----------------------------------------------------
    import re as _re
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    m = _re.search(r"^brotli==(\d+)\.(\d+)\.(\d+)\s*$", req, _re.M)
    check("requirements: brotli >= 1.2.1 (PYSEC-2026-4322)",
          bool(m) and tuple(map(int, m.groups())) >= (1, 2, 1),
          f"-> {m.group(0).strip() if m else 'tidak ada'}")
    try:
        import brotli
        terpasang = tuple(int(x) for x in brotli.__version__.split(".")[:3])
    except Exception:  # noqa: BLE001
        terpasang = (0, 0, 0)
    check("brotli TERPASANG >= 1.2.1 — jalankan: pip install -r requirements.txt",
          terpasang >= (1, 2, 1), f"-> terpasang {terpasang}")

    # --- 5. klaim publik ---------------------------------------------------
    hal_utama = " ".join(b.build_html(
        tanggal="2027-01-01", hari=1, halaman=1, angka=0, gpu=[], gpu_lain=[],
        model=[], lain=[], terbaru=[], terbaru_gpu=[],
        repo="https://github.com/a/b", parser_version=4).split())
    check("tidak lagi mengklaim 'never more' / 'each site’s terms' / "
          "'not logged anywhere'",
          not any(k in hal_utama for k in (
              "never more", "each site’s terms", "not logged")))
    check("menyebut GitHub Pages menyimpan log servernya sendiri",
          "GitHub Pages, which keeps its own server logs" in hal_utama)
    check("pratinjau tautan (og:title) ada di halaman utama",
          'property="og:title"' in hal_utama)
    readme = (ROOT / "README.md").read_text(encoding="utf-8").lower()
    check("README tidak lagi menyebut monetisasi lewat tautan afiliasi",
          "monetisasinya" not in readme and "lewat tautan afiliasi" not in readme)
    lis = (ROOT / "data" / "LICENSE").read_text(encoding="utf-8")
    check("data/LICENSE mengecualikan salinan halaman vendor (data/raw)",
          "data/raw" in lis and "TIDAK" in lis)

    class _Tool:
        slug, name, url, category, enabled = ("acme", "Acme", "https://a.test",
                                              "dev-infra", True)
    asli_muat = b.load_current
    try:
        b.load_current = lambda slug: lama
        halaman = b.build_pages(
            {"acme": _Tool()},
            [{"date": "2026-08-29", "slug": "acme", "kind": "first_seen"},
             {"date": "2026-08-27", "slug": "lain", "kind": "first_seen"}],
            set(), "2026-08-27", "2027-01-01")
    finally:
        b.load_current = asli_muat
    check("halaman tool menyebut tanggal mulai tool ITU (29/08), bukan arsip",
          "since we started tracking on 2026-08-29" in " ".join(
              halaman["t/acme.html"].split()),
          "-> masih tanggal mulai arsip")


class _HandlerBiner(http.server.BaseHTTPRequestHandler):
    """Menyajikan byte apa adanya — untuk meniru jawaban grafana yang rusak."""
    isi: bytes = b""
    hits = 0

    def log_message(self, *a):  # senyapkan
        pass

    def do_GET(self):  # noqa: N802
        if self.path == "/robots.txt":
            body = b"User-agent: *\nAllow: /\n"
        else:
            type(self).hits += 1
            body = type(self).isi
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_isi_tak_terbaca_04_12() -> None:
    """Isi terkompresi yang tak terurai tidak boleh dibandingkan (04/12/2026).

    29/09 s/d 02/12/2026 grafana.com 19 kali menjawab 200 dengan byte
    terkompresi. Halaman itu berstatus "ok" dengan 0 paket, sehingga setiap
    kali tercatat "20 paket hilang", besoknya "20 paket muncul", dan satu
    berkas sampah masuk arsip mentah — padahal vendor tidak mengubah apa pun.
    """
    import asyncio
    import gzip as _gz

    from collector.run import build_parser, main_async

    print("\n34. isi terkompresi yang tak terurai")
    sehat = render("cards.html")
    rusak = _gz.compress(sehat.encode("utf-8"), mtime=0) * 3

    check("penanda: byte terkompresi dikenali",
          normalize.isi_tak_terbaca(rusak.decode("utf-8", errors="replace")))
    fix = sorted((TESTS / "fixtures").glob("*.html"))
    salah = [p.name for p in fix
             if normalize.isi_tak_terbaca(p.read_text(encoding="utf-8"))]
    check("penanda: tidak satu pun fixture sehat terkena",
          bool(fix) and not salah, f"-> {salah}")
    check("penanda: teks kosong / beberapa U+FFFD bukan 'rusak'",
          not normalize.isi_tak_terbaca("")
          and not normalize.isi_tak_terbaca(sehat + "�" * 5))

    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.TCPServer(("127.0.0.1", 0), _HandlerBiner)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tf = _TMP / "targets-biner.yaml"
    tf.write_text(
        "defaults:\n  render: static\n  currency: USD\n  enabled: true\n"
        "targets:\n"
        "  - slug: grafik\n    name: Grafik\n    vendor: Grafik\n"
        f"    category: observability\n"
        f"    url: http://127.0.0.1:{srv.server_address[1]}/pricing\n",
        encoding="utf-8")

    def jalan(tanggal: str, paksa: bool = True) -> dict:
        argv = ["--targets", str(tf), "--date", tanggal, "--concurrency", "1"]
        asyncio.run(main_async(build_parser().parse_args(
            argv + (["--force"] if paksa else []))))
        log = storage.load_run_log(tanggal) or {}
        return {e["slug"]: e for e in log.get("targets", [])}.get("grafik", {})

    def peristiwa(tanggal: str) -> list:
        p = config.CHANGES_DIR / "changes.jsonl"
        if not p.exists():
            return []
        return [c for c in (json.loads(x) for x in
                            p.read_text(encoding="utf-8").splitlines() if x.strip())
                if c.get("slug") == "grafik" and c.get("date") == tanggal]

    try:
        _HandlerBiner.isi = sehat.encode("utf-8")
        e1 = jalan("2026-12-01")
        paket = e1.get("plans_count", 0)
        check("hari 1 (sehat): paket terbaca", paket > 0, f"-> {paket}")

        _HandlerBiner.isi = rusak
        e2 = jalan("2026-12-02")
        check("hari 2 (rusak): status tetap ok + ditandai tak terbaca",
              e2.get("status") == "ok" and e2.get("unreadable") is True,
              f"-> {e2.get('status')} unreadable={e2.get('unreadable')}")
        check("hari 2: TIDAK dicatat sebagai perubahan",
              e2.get("changed") is False and not peristiwa("2026-12-02"),
              f"-> changed={e2.get('changed')} peristiwa={len(peristiwa('2026-12-02'))}")
        check("hari 2: sampah TIDAK masuk arsip mentah",
              not (config.RAW_DIR / "grafik" / "2026-12-02.html.gz").exists())
        cur = json.loads((config.CURRENT_DIR / "grafik.json").read_text(encoding="utf-8"))
        check("hari 2: rekaman kemarin tidak tertimpa",
              len(cur.get("plans") or []) == paket,
              f"-> {len(cur.get('plans') or [])} paket")

        hits = _HandlerBiner.hits
        jalan("2026-12-02", paksa=False)
        check("hari 2: run cadangan TIDAK mengambil ulang (satu permintaan/hari)",
              _HandlerBiner.hits == hits, f"-> {_HandlerBiner.hits - hits} permintaan tambahan")

        _HandlerBiner.isi = sehat.encode("utf-8")
        e3 = jalan("2026-12-03")
        check("hari 3 (pulih): tidak ada 'paket muncul' palsu",
              e3.get("changed") is False and not peristiwa("2026-12-03"),
              f"-> changed={e3.get('changed')} kind={e3.get('change_kind')}")
    finally:
        srv.shutdown()
        srv.server_close()


def test_tahan_lonjakan_dan_riset_26_12() -> None:
    """Lonjakan >= 3x tidak tampil sebelum diperiksa; halaman riset jujur.

    23-26/12/2026 baris pertama halaman utama berbunyi "Modal +363746%":
    tarif per detik ditulis ulang per jam. Seluruh 92 sinyal software & API
    lalu diperiksa ke arsip mentah: 59 palsu, 33 nyata.
    """
    print("\n37. lonjakan ditahan + halaman riset")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site as b

    if not hasattr(b, "ditahan"):
        check("build_site punya penahan lonjakan", False, "-> kode lama")
        return

    def ubah(slug, dari, ke, *, model=False, tgl="2026-12-23"):
        a, z = {"amount": dari, "raw": str(dari)}, {"amount": ke, "raw": str(ke)}
        return {"date": tgl, "slug": slug, "kind": "price_change",
                "plan_events": [] if model else [
                    {"type": "price_changed", "plan": "P", "from": a, "to": z}],
                "model_events": [{"type": "model_price_changed", "model": "M",
                                  "changes": [{"field": "in", "from": a,
                                               "to": z}]}] if model else []}

    def tahan(c, kor=frozenset(), yakin=frozenset(), gpu=frozenset()):
        return bool(b.ditahan([c], set(kor), set(yakin), set(gpu)))

    check("Modal 23/12 (per detik -> per jam) ditahan",
          tahan(ubah("modal", 0.000039, 0.1419)))
    check("turun drastis juga ditahan", tahan(ubah("x", 400, 0.023)))
    check("ke/dari nol ditahan", tahan(ubah("x", 0.0015, 0, model=True)))
    check("tepat 3x ditahan walau float 2.9999",
          tahan(ubah("x", 0.0045, 0.0015, model=True)))
    check("perubahan wajar TIDAK ditahan (+100%)",
          not tahan(ubah("airbyte", 10, 20)))
    check("sudah dikonfirmasi -> dilepas",
          not tahan(ubah("huggingface", 50, 500),
                    yakin={("2026-12-23", "huggingface")}))
    check("sewa GPU dikecualikan (harga pasar)",
          not tahan(ubah("vast-ai", 0.66, 0.11), gpu={"vast-ai"}))
    c = ubah("x", 1, 9)
    kunci = b.ditahan([c], set(), set(), set())
    check("yang ditahan tidak dihitung maupun tampil",
          not b.counted(c, kunci)
          and not b.recent_rows([c], kunci, "2026-12-24"))

    # 28/12/2026: run dari negara lain; Suno menulis "$" polos.
    def pindah(slug, jenis="currency_changed", tgl="2026-12-28"):
        return {"date": tgl, "slug": slug, "kind": "plan_detail_change",
                "plan_events": [{"type": jenis, "plan": "P"}]}

    suno = ubah("suno", 10, 14, tgl="2026-12-28")
    lain = ubah("jira", 10, 12, tgl="2026-12-27")
    ramai = [pindah("stripe"), pindah("monday", "locale_changed"), suno, lain]
    check("hari wilayah lain: Suno $10 -> $14 ditahan, hari lain tidak",
          b.ditahan(ramai, set(), set(), set())
          == {("2026-12-28", "suno", "price_change")})
    check("satu vendor saja berpindah mata uang -> tidak menahan yang lain",
          not b.ditahan([pindah("stripe"), suno], set(), set(), set()))
    check("hari wilayah lain: yang dikonfirmasi tetap dilepas",
          not b.ditahan(ramai, set(), {("2026-12-28", "suno")}, set()))

    # 31/12/2026: Better Stack membuka halaman di pusat data Eropa.
    def daftar(persen):
        c = ubah("betterstack", 100, 91.4, tgl="2026-12-31")
        dasar = c["plan_events"][0]
        c["plan_events"] = [dict(dasar, plan=f"S{i}", pct_change=p)
                            for i, p in enumerate(persen)]
        return c

    check("14 angka turun tepat 8,6% -> ditahan", tahan(daftar([-8.6] * 14)))
    check("banyak angka dengan persentase berbeda TIDAK ditahan (fal 02/10)",
          not tahan(daftar([33.3, 33.8, 52.8, 33.8, 57.3, 27.8])))
    check("tiga angka turun 10% TIDAK ditahan (Together 10/12)",
          not tahan(daftar([-10, -10, -10])))

    # confirmed.jsonl disunting tangan: baris rusak tidak boleh menjatuhkan.
    asli = storage.CONFIRMED_LOG
    try:
        storage.CONFIRMED_LOG = _TMP / "confirmed.jsonl"
        storage.CONFIRMED_LOG.write_text(
            '{"date":"2026-11-21","slug":"huggingface"}\nrusak\n[1]\n',
            encoding="utf-8")
        check("confirmed.jsonl: baris rusak dilewati, yang sah terbaca",
              storage.load_confirmed() == {("2026-11-21", "huggingface")})
    finally:
        storage.CONFIRMED_LOG = asli

    import csv
    with b.DATA_RISET.open(encoding="utf-8", newline="") as fh:
        baris = list(csv.DictReader(fh))
    palsu = [x for x in baris if x["verdict"] == "false"]
    nyata = [x for x in baris if x["verdict"] == "real"]
    check("data riset: setiap sinyal punya putusan",
          len(palsu) + len(nyata) == len(baris) > 0)
    check("data riset: setiap yang palsu punya sebab & penjelasan",
          all(x["cause"] in b.SEBAB and x["note"] for x in palsu))
    # Dibaca dari repo asli: config.CHANGES_DIR di tes menunjuk folder uji.
    kor = {(k["date"], k["slug"]) for k in (json.loads(x) for x in (
        ROOT / "data/changes/corrections.jsonl").read_text(
            encoding="utf-8").splitlines() if x.strip())}
    check("data riset cocok dengan catatan koreksi",
          all((x["date"], x["slug"]) in kor for x in palsu)
          and not any((x["date"], x["slug"]) in kor for x in nyata))
    # Angka "33 of 59" dan "3 of 33" tertulis di artikel; dihitung ulang.
    log = {(e["date"], e["slug"]): e for e in (json.loads(x) for x in (
        ROOT / "data/changes/changes.jsonl").read_text(
            encoding="utf-8").splitlines() if x.strip())}

    def besar(rows):
        return sum(b.rasio_terbesar(log[(x["date"], x["slug"])]) >= 3 - 1e-9
                   for x in rows)

    hal = b.halaman_riset(repo="https://github.com/a/b")
    rapi = " ".join(hal.split())
    check("artikel: klaim aturan 3x sesuai hasil hitung ulang",
          f"stopped {besar(palsu)} of the {len(palsu)} false changes and "
          f"delayed {besar(nyata)} of the {len(nyata)} real ones" in rapi,
          f"-> {besar(palsu)}/{len(palsu)} {besar(nyata)}/{len(nyata)}")
    check("artikel tidak memuat teks kerja bahasa Indonesia",
          not any(k in rapi for k in (" bukan ", " adalah ", "kolom ")))


def test_audit_cakupan_15_11() -> None:
    """Alat audit cakupan — dibuat 15/11/2026.

    Status `132/132 ok` hanya berarti HTTP-nya berhasil. Dua kali dalam sebulan
    sumber data lenyap sambil tetap melaporkan ok (fal & fireworks 23/10;
    baseten & gemini 03/11), dan keduanya ketahuan bukan dari status melainkan
    dari membandingkan JUMLAH BARIS per target antar hari.

    Pemeriksaan itu selama ini diketik ulang dari ingatan tiap sesi — dan
    terbukti bocor: ClickUp turun 16 -> 6 baris pada 29/10 dan TIDAK terlihat
    di empat pemeriksaan berikutnya, karena jendela 7 hari yang dipakai sudah
    sama-sama berisi angka yang baru. Jendela 14 hari di alat ini menangkapnya
    (lalu terbukti sah: vendor memang membuang blok paket lamanya).

    Alat ini hanya MEMBACA `data/runs/*.json` — tidak menyentuh jaringan.
    """
    print("\n32. alat audit cakupan")
    sys.path.insert(0, str(ROOT / "scripts"))
    import audit_cakupan
    from collector import config as cfg

    tmp = _TMP / "runs-audit"
    tmp.mkdir(exist_ok=True)

    def tulis(tanggal, isi):
        (tmp / f"{tanggal}.json").write_text(json.dumps({
            "date": tanggal,
            "targets": [{"slug": s, "plans_count": p, "models_count": m}
                        for s, p, m in isi],
        }), encoding="utf-8")

    # 4 hari: dua jendela 2 hari. anjlok menyusut, tetap stabil, tumbuh naik.
    for t in ("2026-01-01", "2026-01-02"):
        tulis(t, [("anjlok", 10, 0), ("tetap", 5, 0), ("tumbuh", 1, 0),
                  ("lenyap", 4, 0)])
    for t in ("2026-01-03", "2026-01-04"):
        tulis(t, [("anjlok", 2, 0), ("tetap", 5, 0), ("tumbuh", 9, 0),
                  ("lenyap", 0, 0)])

    runs_asli, audit_asli = cfg.RUNS_DIR, audit_cakupan.RUNS
    muat_asli = audit_cakupan.config.load_targets

    class T:
        def __init__(self, slug):
            self.slug, self.enabled = slug, True

    try:
        cfg.RUNS_DIR = audit_cakupan.RUNS = tmp
        audit_cakupan.config.load_targets = lambda: [
            T("anjlok"), T("tetap"), T("tumbuh"), T("lenyap")]
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            kode = audit_cakupan.main_untuk_uji(hari=2)
        keluar = buf.getvalue()
        check("sumber yang menyusut >50% dilaporkan",
              "anjlok" in keluar and "10 ->    2" in keluar.replace("  ", "  "),
              f"-> {keluar}")
        check("sumber yang jatuh ke nol dilaporkan terpisah",
              "LENYAP" in keluar and "lenyap" in keluar)
        check("sumber yang stabil TIDAK diributkan",
              keluar.count("tetap") == 0, f"-> {keluar}")
        check("pertumbuhan ikut dilaporkan", "tumbuh" in keluar)
        check("ada yang menyusut -> kode keluar 1 (bisa dipakai penjaga)",
              kode == 1, f"-> {kode}")

        # Semua stabil -> tenang, kode keluar 0.
        for t in ("2026-01-03", "2026-01-04"):
            tulis(t, [("anjlok", 10, 0), ("tetap", 5, 0), ("tumbuh", 1, 0),
                      ("lenyap", 4, 0)])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            kode = audit_cakupan.main_untuk_uji(hari=2)
        check("tidak ada yang menyusut -> kode keluar 0", kode == 0, f"-> {kode}")
    finally:
        cfg.RUNS_DIR, audit_cakupan.RUNS = runs_asli, audit_asli
        audit_cakupan.config.load_targets = muat_asli


def test_label_kolom_29_10() -> None:
    """Label kolom sementara tidak boleh berbahasa Indonesia di halaman publik.

    Tabel tanpa judul kolom diberi nama menurut posisi — "kolom 2" — dan
    sampai 29/10/2026 baris seperti
        "Fly.io · shared-cpu-1x · 256MB · kolom 2 · $0.0027 -> $0.0030"
    benar-benar tayang begitu di halaman utama berbahasa Inggris. Diukur:
    87 sel di 9 situs memakai label itu (perplexity-api, datadog, fly-io,
    mongodb-atlas, northflank, voyage-ai, trigger-dev, together-ai, sentry).

    Diterjemahkan HANYA saat ditampilkan. Kunci di dalam arsip sengaja TIDAK
    diubah: mengganti kunci membuat pembanding kehilangan pasangan kolomnya
    selama satu hari (perbandingan per-kolom memakai nama kolom), dan itu
    harga yang tidak perlu dibayar demi sebuah label.
    """
    print("\n31. label kolom sementara di halaman publik")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site

    check("'kolom 2' -> 'column 2'",
          build_site.label_kolom("kolom 2") == "column 2",
          f'-> {build_site.label_kolom("kolom 2")!r}')
    check("label sungguhan tidak disentuh",
          build_site.label_kolom("$ per 1m input tokens")
          == "$ per 1m input tokens"
          and build_site.label_kolom("cache input") == "cache input")
    check("label kosong tidak meledak", build_site.label_kolom(None) == "")
    check("nama baris memakai label Inggris",
          build_site.item_model("shared-cpu-1x · 256MB", "kolom 2")
          == "shared-cpu-1x · 256MB · column 2",
          f'-> {build_site.item_model("shared-cpu-1x · 256MB", "kolom 2")!r}')

    # Penjaga sesungguhnya: tidak boleh ada kata "kolom N" di HTML publik.
    ubah = [{
        "date": "2026-10-02", "slug": "fly-io", "name": "Fly.io",
        "url": "https://fly.io/pricing/", "kind": "price_change",
        "plan_events": [],
        "model_events": [{"type": "model_price_changed", "model": "shared-cpu-1x",
                          "unit": "", "changes": [
                              {"field": "kolom 2",
                               "from": {"raw": "$0.0027", "amount": 0.0027},
                               "to": {"raw": "$0.0030", "amount": 0.003},
                               "pct_change": 11.11}]}],
    }]
    baris = build_site.recent_rows(ubah, set(), "2026-10-02")
    check("tabel perubahan memakai label Inggris",
          baris and "column 2" in baris[0]["item"]
          and "kolom" not in baris[0]["item"], f"-> {baris}")
    berkas, _, _ = build_site.build_bulanan(
        ubah, set(), set(), halaman=134,
        repo="https://github.com/szeto214/ai-pricing-tracker", parser_version=4)
    hal = berkas.get("m/2026-10.html", "")
    check("halaman bulanan juga bebas kata 'kolom'",
          "column 2" in hal and "kolom" not in hal,
          "-> masih ada kata bahasa Indonesia di halaman publik")


def test_tabel_grid_26_10() -> None:
    """Tabel harga yang dibangun dari grid div (26/10/2026).

    23/10 dua vendor sekaligus membuang `<table>` dari halaman harganya:
      fal.ai        5 tabel -> 0 tabel, 86 baris model menguap semalam
      fireworks-ai  4 tabel -> 0 tabel, 20 baris model menguap
    Angkanya MASIH ADA di HTML statis — hanya bungkusnya yang berganti menjadi
    grid div. Tanpa pembaca ini arsip kehilangan sumber sinyal per-baris
    terbesarnya tanpa satu pun vendor mengubah harga. Dibuktikan dengan
    mengurai ulang arsip mentah: kode yang sama menghasilkan 5 tabel pada
    halaman fal 21/10 dan 0 tabel pada 23/10, jadi yang berubah halamannya.

    Penandanya struktural, bukan nama kelas CSS. Yang paling menentukan:
    baris pertama harus dikenali `modeltable._find_header` sebagai judul
    kolom sungguhan. Diukur pada SELURUH arsip (1251 berkas): tanpa syarat itu
    ikut masuk "tabel" tanpa judul yang kolomnya dinamai menurut POSISI, dan
    Nebius 23/09 saja melahirkan 9 "perubahan harga" palsu — seluruhnya angka
    yang bergeser satu kolom ($7.15 pindah dari kolom 5 ke kolom 4).

    Hasil A/B seluruh arsip sesudah disempitkan: **peristiwa paket IDENTIK**
    (1692 = 1692), 6 peristiwa `model_removed` PALSU hilang (fal 23/10 —
    modelnya tidak pernah pergi, pembacanya yang buta), dan 16 peristiwa baru
    muncul, semuanya dari baseten yang halamannya juga grid. Dua di antaranya
    perubahan harga, dan keduanya diperiksa ke arsip mentah:
    DeepSeek V4.1 Flash cache input $0.03 -> $0.007 (input & output tidak
    bergerak) dan Beam cache input $0.13 -> $0.04 pada hari yang sama dengan
    penurunan Beam $1.30 -> $0.40 yang sudah terverifikasi.

    Angka lama tidak ada satu pun yang berubah, jadi PARSER_VERSION TIDAK
    dinaikkan — sama seperti penambahan batas tabel 08/10.
    """
    print("\n30. tabel harga dari grid div")
    from collector import normalize, extract

    def grid(html):
        proc = normalize.process(f"<!doctype html><html><body>{html}</body></html>")
        return extract._tabel_grid(proc["soup"], max_tables=6, max_rows=80,
                                   max_cols=12)

    baik = """
    <div class="t">
      <div class="r"><div>Model</div><div>Input</div><div>Output</div></div>
      <div class="r"><div>nimbus-small</div><div>$0.15</div><div>$0.60</div></div>
      <div class="r"><div>nimbus-medium</div><div>$1.10</div><div>$4.40</div></div>
      <div class="r"><div>nimbus-large</div><div>$5.00</div><div>$15.00</div></div>
    </div>"""
    g = grid(baik)
    check("grid berjudul terbaca sebagai tabel", len(g) == 1, f"-> {len(g)}")
    if g:
        check("baris judulnya utuh", g[0]["rows"][0] == ["Model", "Input", "Output"],
              f'-> {g[0]["rows"][0]}')
        check("seluruh baris data ikut", len(g[0]["rows"]) == 4,
              f'-> {len(g[0]["rows"])}')
        from collector.modeltable import extract_model_tables
        m = extract_model_tables(g)
        check("harga per model terbaca dari grid",
              len(m) == 3 and m[0]["prices"]["input"]["amount"] == 0.15,
              f"-> {m}")

    tanpa_judul = """
    <div class="t">
      <div class="r"><div>nimbus-small</div><div>$0.15</div></div>
      <div class="r"><div>nimbus-medium</div><div>$1.10</div></div>
      <div class="r"><div>nimbus-large</div><div>$5.00</div></div>
    </div>"""
    check("grid tanpa baris judul DITOLAK (kolom tanpa nama tidak bisa "
          "dibandingkan)", grid(tanpa_judul) == [], f"-> {grid(tanpa_judul)}")

    judul_berharga = """
    <div class="t">
      <div class="r"><div>Model</div><div>$0.15</div><div>Output</div></div>
      <div class="r"><div>a</div><div>$0.15</div><div>$0.60</div></div>
      <div class="r"><div>b</div><div>$1.10</div><div>$4.40</div></div>
      <div class="r"><div>c</div><div>$5.00</div><div>$15.00</div></div>
    </div>"""
    check("baris judul yang memuat harga DITOLAK",
          grid(judul_berharga) == [], f"-> {grid(judul_berharga)}")

    menu = """
    <div class="nav">
      <div class="r"><div>Product</div><div>Docs</div></div>
      <div class="r"><div>Pricing</div><div>Blog</div></div>
      <div class="r"><div>About</div><div>Careers</div></div>
    </div>"""
    check("grid tanpa harga sama sekali DITOLAK", grid(menu) == [],
          f"-> {grid(menu)}")

    # Halaman responsif memuat dua salinan sel yang sama (desktop + ponsel).
    check("sel kembar responsif dirapikan",
          extract._rapikan_sel("Beam Beam") == "Beam"
          and extract._rapikan_sel("NVIDIA HGX B300") == "NVIDIA HGX B300",
          f'-> {extract._rapikan_sel("Beam Beam")!r}')

    # <table> sungguhan TIDAK boleh terbaca dua kali.
    html = render("apitable.html")
    proc = normalize.process(html)
    res = extract.extract("nimbus", proc["soup"], html)
    check("tabel sungguhan tidak terbaca dua kali",
          len(res["tables"]) == 1, f'-> {len(res["tables"])} tabel')


def test_halaman_bulanan_23_10() -> None:
    """Halaman ringkasan bulanan — dikerjakan 23/10/2026.

    Alasannya diukur, bukan selera. Google Search Console 23/10: **0 klik dan
    4 tayangan dalam 3 bulan, 4 halaman terindeks dari 135**. Seratus tiga
    puluh lima halaman yang saling mirip tidak akan pernah mengalahkan halaman
    harga resmi vendornya sendiri. Yang bisa dikutip orang adalah CERITA satu
    bulan ("Atlassian menaikkan Jira dan Confluence ~7% serempak 14/10, ini
    buktinya") — satu halaman, satu tautan, satu rentang waktu.

    Syarat yang dikunci di sini:
      1. satu halaman untuk tiap bulan yang ada di arsip, dan semuanya masuk
         sitemap (tanpa itu halaman baru tidak akan pernah ditemukan);
      2. halaman bulanan TIDAK memuat tanggal hari ini — begitu bulannya
         lewat, berkasnya tidak pernah berubah lagi;
      3. peristiwa yang sudah dikoreksi TIDAK boleh muncul di sana;
      4. alasan koreksi berbahasa Indonesia TIDAK boleh bocor ke halaman
         publik yang berbahasa Inggris (keputusan pemilik 18/09) — yang
         ditampilkan hanya `reason_en`, dan koreksi yang belum punya versi
         Inggris tetap tampil dengan tautan ke catatan lengkapnya;
      5. `corrections.jsonl` tetap TAMBAH-SAJA: baris pelengkap dengan kunci
         yang sama digabung menjadi satu baris tampilan.
    """
    print("\n29. halaman ringkasan bulanan")
    sys.path.insert(0, str(ROOT / "scripts"))
    import build_site

    check("label bulan terbaca manusia",
          build_site.label_bulan("2026-10") == "October 2026",
          f'-> {build_site.label_bulan("2026-10")}')
    check("bulan tak wajar tidak meledak",
          build_site.label_bulan("bukan-bulan") == "bukan-bulan")

    ubah = [
        {"date": "2026-10-14", "slug": "jira", "name": "Jira",
         "url": "https://x/jira", "kind": "price_change",
         "plan_events": [{"type": "price_changed", "plan": "Standard",
                          "from": {"raw": "$7.91", "amount": 7.91},
                          "to": {"raw": "$8.48", "amount": 8.48},
                          "pct_change": 7.21}], "model_events": []},
        {"date": "2026-10-16", "slug": "runpod", "name": "RunPod",
         "url": "https://x/runpod", "kind": "price_change",
         "plan_events": [{"type": "price_changed", "plan": "Community Cloud",
                          "from": {"raw": "0.16", "amount": 0.16},
                          "to": {"raw": "0.50", "amount": 0.50},
                          "pct_change": 212.5}], "model_events": []},
        {"date": "2026-09-03", "slug": "coderabbit", "name": "CodeRabbit",
         "url": "https://x/cr", "kind": "price_change",
         "plan_events": [{"type": "price_changed", "plan": "Pro",
                          "from": {"raw": "$0.50", "amount": 0.5},
                          "to": {"raw": "$0.40", "amount": 0.4},
                          "pct_change": -20}], "model_events": []},
    ]
    koreksi = {("2026-10-16", "runpod", "price_change")}

    okt = build_site.baris_bulan(ubah, koreksi, "2026-10")
    check("hanya peristiwa bulan itu yang masuk",
          [r["date"] for r in okt] == ["2026-10-14"], f"-> {okt}")
    check("peristiwa yang sudah dikoreksi tidak pernah muncul",
          all("RunPod" != r["vendor"] for r in okt), f"-> {okt}")
    sep = build_site.baris_bulan(ubah, koreksi, "2026-09")
    check("bulan lain tidak bocor", len(sep) == 1 and sep[0]["vendor"] == "CodeRabbit",
          f"-> {sep}")

    berkas, url, tautan = build_site.build_bulanan(
        ubah, koreksi, set(), halaman=134,
        repo="https://github.com/szeto214/ai-pricing-tracker", parser_version=4)
    check("satu halaman untuk tiap bulan di arsip",
          sorted(berkas) == ["m/2026-09.html", "m/2026-10.html"],
          f"-> {sorted(berkas)}")
    check("tiap halaman bulanan masuk sitemap",
          len(url) == 2 and all(u[0].endswith(".html") for u in url),
          f"-> {url}")
    check("halaman utama menautkan tiap bulan",
          "m/2026-10.html" in tautan and "m/2026-09.html" in tautan,
          f"-> {tautan}")

    hal = berkas["m/2026-10.html"]
    hari_ini = dt.date.today().isoformat()
    check("halaman bulanan tidak memuat tanggal hari ini",
          hari_ini not in hal or hari_ini.startswith("2026-10-14"),
          "-> ada tanggal hari ini; berkas akan berubah tiap hari")
    check("angka yang nyata tampil", "$8.48" in hal and "Jira" in hal)
    check("angka yang sudah dikoreksi tidak tampil",
          "Community Cloud" not in hal and "212.5" not in hal)
    rapat = " ".join(hal.split())
    check("tiap halaman bulanan menyatakan batas akurasi",
          "can be wrong" in rapat
          and "belong to their respective owners" in rapat,
          "-> peringatan akurasi/merek dagang hilang dari halaman bulanan")
    check("tetap menyatakan tanpa iklan dan tanpa pelacakan",
          "No ads, no affiliate links, no tracking" in hal)

    # --- alasan koreksi: hanya versi Inggris yang boleh tampil -------------
    import json as _json
    asli = build_site.storage.CORRECTIONS_LOG
    tmp = _TMP / "corrections-uji.jsonl"
    tmp.write_text(
        _json.dumps({"date": "2026-10-16", "slug": "runpod",
                     "kind": "price_change", "events_excluded": 2,
                     "reason": "LABEL RADIO yang diulang di setiap kartu"},
                    ensure_ascii=False) + "\n"
        + _json.dumps({"date": "2026-10-16", "slug": "runpod",
                       "kind": "price_change", "events_excluded": 2,
                       "reason_en": "radio labels repeated on every card"},
                      ensure_ascii=False) + "\n"
        + _json.dumps({"date": "2026-10-02", "slug": "langchain",
                       "kind": "price_change", "events_excluded": 1,
                       "reason": "blok KALKULATOR, bukan paket"},
                      ensure_ascii=False) + "\n",
        encoding="utf-8")
    try:
        build_site.storage.CORRECTIONS_LOG = tmp
        rinci = build_site.koreksi_rinci()
        check("baris pelengkap digabung, bukan menambah baris baru",
              len(rinci) == 2, f"-> {len(rinci)} baris")
        runpod = [k for k in rinci if k["slug"] == "runpod"][0]
        check("baris pelengkap membawa alasan versi Inggris",
              runpod.get("reason_en") == "radio labels repeated on every card"
              and runpod.get("events_excluded") == 2, f"-> {runpod}")
        berkas2, _, _ = build_site.build_bulanan(
            ubah, koreksi, set(), halaman=134,
            repo="https://github.com/szeto214/ai-pricing-tracker",
            parser_version=4)
        hal2 = berkas2["m/2026-10.html"]
        check("alasan versi Inggris tampil",
              "radio labels repeated on every card" in hal2)
        check("alasan bahasa Indonesia TIDAK bocor ke halaman Inggris",
              "LABEL RADIO" not in hal2 and "KALKULATOR" not in hal2,
              "-> teks bahasa Indonesia muncul di halaman publik")
        check("koreksi tanpa versi Inggris tetap tampil dengan tautannya",
              "langchain" in hal2 and "see the full record" in hal2)
    finally:
        build_site.storage.CORRECTIONS_LOG = asli


def test_kolom_ganti_nama_21_10() -> None:
    """Kolom tabel berganti NAMA bukan perubahan harga (21/10/2026).

    OpenAI 21/10 tercatat **+5900%** dan **+3900%** dalam satu hari pada baris
    "Text". Tidak ada angka yang bergerak — yang berganti judul kolomnya:

      10/10  modality $4.00 | input $0.40 | cached input $24.00
      21/10  modality $4.00 | input $24.00 | output / cost $0.40

    Pembanding mencocokkan per NAMA KOLOM, jadi $24.00 yang semula berdiri di
    "cached input" kini berdiri di "input" dan terbaca sebagai lonjakan.
    Himpunan angka barisnya identik: {4.00, 0.40, 24.00} kemarin dan hari ini.

    Penjaganya karena itu dibuat sesempit mungkin dan berbasis bukti, bukan
    tebakan: kalau TIDAK ADA satu angka pun di baris itu yang berubah, tidak
    ada harga yang bergerak. Kalau ada kolom baru ATAU ada angka yang benar-
    benar berubah, himpunannya berbeda dan peristiwanya tetap dicatat penuh.

    Diukur dengan memutar ulang SELURUH arsip mentah (1251 berkas, 140 situs)
    sebelum dan sesudah: 1981 peristiwa di kedua sisi, **tepat 2 berpindah
    label** — dua baris "Text" OpenAI itu — dan **nol nilai baru muncul**. Ke-
    20 peristiwa `model_price_changed` lain (DeepInfra, fal.ai, Fly.io) tidak
    tersentuh sama sekali.
    """
    print("\n28. kolom berganti nama bukan perubahan harga")
    from collector.modeltable import diff_models

    def baris(key, **kolom):
        return [{"key": key, "model": "Text", "unit": "",
                 "prices": {k.replace("_", " "): {"raw": f"${v:.2f}", "amount": v}
                            for k, v in kolom.items()}}]

    kemarin = baris("text", modality=4.00, input=0.40, cached_input=24.00)
    hari_ini = baris("text", modality=4.00, input=24.00, output_cost=0.40)
    ev = diff_models(kemarin, hari_ini)
    jenis = [e["type"] for e in ev]
    check("angka sama, kolom berganti nama -> BUKAN perubahan harga",
          "model_price_changed" not in jenis
          and "model_price_relabeled" in jenis, f"-> {jenis}")

    balik = [e["type"] for e in diff_models(hari_ini, kemarin)]
    check("arah sebaliknya juga tertahan",
          "model_price_changed" not in balik, f"-> {balik}")

    # Harga yang SUNGGUHAN bergerak tetap tercatat penuh.
    naik = diff_models(
        baris("text", modality=4.00, input=0.40),
        baris("text", modality=4.00, input=0.50))
    check("kenaikan nyata pada kolom yang sama tetap tercatat",
          [e["type"] for e in naik] == ["model_price_changed"], f"-> {naik}")

    # Kolom berganti nama TAPI satu angka ikut berubah -> tetap dilaporkan.
    campur = diff_models(
        baris("text", modality=4.00, input=0.40, cached_input=24.00),
        baris("text", modality=4.00, input=24.00, output_cost=0.55))
    check("kolom berganti nama tapi ada angka berubah tetap dilaporkan",
          [e["type"] for e in campur] == ["model_price_changed"],
          f"-> {[e['type'] for e in campur]}")

    # Sel tanpa angka tidak boleh menjatuhkan pembanding.
    aman = [{"key": "x", "model": "X", "unit": "",
             "prices": {"input": {"raw": "Custom", "amount": None},
                        "output": {"raw": "$1.00", "amount": 1.0}}}]
    aman2 = [{"key": "x", "model": "X", "unit": "",
              "prices": {"input": {"raw": "Custom", "amount": None},
                         "output": {"raw": "$2.00", "amount": 2.0}}}]
    hasil = [e["type"] for e in diff_models(aman, aman2)]
    check("sel tanpa angka tidak menjatuhkan pembanding",
          hasil == ["model_price_changed"], f"-> {hasil}")


def test_batas_tabel_08_10() -> None:
    """Pengumpan tabel tidak boleh lebih sempit daripada pembacanya (08/10/2026).

    `modeltable.MAX_TABLES` = 20, tetapi `extract_tables` hanya menyimpan 8
    tabel pertama. Dua belas tabel teratas tidak pernah sampai ke pembacanya:
    DeepInfra terbaca 28 dari 56 model, dan seluruh tabel fine-tuning
    Together AI tidak pernah terlihat sama sekali.

    A/B pada seluruh arsip mentah: 0 paket berubah, 0 paket muncul/hilang,
    0 baris model lama hilang atau berubah — murni menambah 83 baris model di
    5 situs. Nama yang tampil ke pembaca tetap bersih ("Mixtral 8x7B Instruct
    v0.1"), karena halaman publik memakai `model`, bukan kunci internalnya.
    """
    print("\n26. batas tabel sama lebar dengan pembacanya")
    from bs4 import BeautifulSoup

    from collector.extract import extract_tables
    from collector.modeltable import MAX_TABLES

    tabel = "".join(
        f"<table><tr><th>Model</th><th>Price</th></tr>"
        f"<tr><td>m{i}</td><td>${i}.00</td></tr></table>" for i in range(20))
    hasil = extract_tables(BeautifulSoup(f"<body>{tabel}</body>", "lxml"))
    check("tabel yang tersimpan tidak lebih sedikit daripada MAX_TABLES",
          len(hasil) >= MAX_TABLES, f"-> {len(hasil)} dari {MAX_TABLES}")
    check("tabel ke-20 benar-benar ikut tersimpan",
          any(r == ["m19", "$19.00"] for t in hasil for r in t["rows"]),
          f"-> {len(hasil)} tabel")
    # Batas tetap ada: halaman dengan ratusan tabel tidak boleh membengkakkan
    # rekaman harian tanpa batas.
    banyak = "".join(
        f"<table><tr><th>a</th></tr><tr><td>${i}</td></tr></table>"
        for i in range(60))
    check("batas atas tetap dijaga",
          len(extract_tables(BeautifulSoup(f"<body>{banyak}</body>", "lxml"))) <= 20,
          "-> lebih dari 20 tabel tersimpan")


def main() -> int:
    print(f"data uji: {config.DATA_DIR}")
    test_hash_stability()
    test_nested_noise()
    test_site_chrome_noise()
    test_extraction()
    test_secret_redaction()
    test_plan_name_sanity()
    test_phantom_free()
    test_jsonld_only_pages()
    test_parser_version_guard()
    test_corrections_log()
    test_model_tables()
    test_model_table_shapes()
    test_price_moves_need_a_moving_number()
    test_free_name_contradiction()
    test_settle_ms()
    test_heading_tail()
    test_target_diagnosis()
    test_one_request_per_page()
    test_change_classification()
    test_diff()
    test_end_to_end()
    test_site_builder()
    test_audit_2026_09_10()
    test_refusal_is_final_for_the_day()
    test_empat_digit_tanpa_koma()
    test_halaman_publik_16_09()
    test_halaman_per_tool_17_09()
    test_feed_dan_penyaring_18_09()
    test_gerbang_tiga_lapis()
    test_kartu_berisi_tabel_18_09()
    test_kartu_grid_div_26_09()
    test_harga_coret_28_09()
    test_mata_uang_beda_29_09()
    test_pindah_mata_uang_halaman_03_10()
    test_satuan_lebih_lengkap_05_10()
    test_satuan_beda_08_10()
    test_batas_tabel_08_10()
    test_nama_paket_ganda_16_10()
    test_kolom_ganti_nama_21_10()
    test_halaman_bulanan_23_10()
    test_tabel_grid_26_10()
    test_label_kolom_29_10()
    test_audit_cakupan_15_11()
    test_workflow_tarik_sebelum_ambil_26_11()
    test_isi_tak_terbaca_04_12()
    test_judul_kalkulator_07_12()
    test_brotli_dan_arsip_14_12()
    test_tahan_lonjakan_dan_riset_26_12()
    test_audit_menyeluruh_02_01_2027()
    test_skrip_cadangan()

    print("\n" + "=" * 60)
    if FAILURES:
        print(f"{len(FAILURES)} dari {CHECKS} pemeriksaan GAGAL:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print(f"semua {CHECKS} pemeriksaan lulus")
    return 0


if __name__ == "__main__":
    code = main()
    shutil.rmtree(_TMP, ignore_errors=True)
    raise SystemExit(code)
