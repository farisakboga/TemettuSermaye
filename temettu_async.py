"""
temettu_async.py
----------------
Kaynak: https://fvt.com.tr/sermaye-temettu

Sayfadaki her yil sekmesini, Temettuler / Sermaye Artirimlari sekmelerini ve
Bekleyenler / Tamamlananlar listelerini gezip temettu_verileri.json dosyasini
uretir. JSON yapisi eskisiyle aynidir, index.html degismeden calisir.

FVT'nin kapsamadigi eski yillar (ornegin 2019 oncesi) mevcut JSON'dan korunur.
Bir sorun olursa JSON'a DOKUNULMAZ, debug/ klasorune inceleme dosyalari yazilir.

Kurulum:
  pip install playwright
  playwright install chromium
"""

import asyncio
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from playwright.async_api import async_playwright, Page

URL        = os.environ.get("KAYNAK_URL", "https://fvt.com.tr/sermaye-temettu")
CIKTI_JSON = "temettu_verileri.json"
DEBUG_DIR  = Path("debug")
MIN_ORAN   = 0.6   # Yeni veri, ayni yillardaki eski kayit sayisinin en az %60'i olmali

SERMAYE_AKTIF = False   # True: sermaye artirimlari da cekilir
SEKMELER = {"temettu": r"Temettüler"}
if SERMAYE_AKTIF:
    SEKMELER["sermaye_artirimi"] = r"Sermaye Artırımları"
DURUMLAR = ["Bekleyenler", "Tamamlananlar"]

AYLAR = ["oca", "sub", "mar", "nis", "may", "haz", "tem", "agu", "eyl", "eki", "kas", "ara"]

# Sayfadaki tabloyu okur: once <table>, yoksa div tabanli izgara
TABLO_JS = r"""
() => {
  const gorunur = e => e.getClientRects().length > 0;
  const temiz = e => (e.innerText || '').trim().replace(/\s+/g, ' ');

  for (const t of [...document.querySelectorAll('table')].filter(gorunur)) {
    const h = [...t.querySelectorAll('thead th, thead td')].map(temiz);
    if (!h.some(x => /hisse|sembol|kod/i.test(x))) continue;
    const rows = [...t.querySelectorAll('tbody tr')]
      .map(tr => [...tr.querySelectorAll('td')].map(temiz));
    return { headers: h, rows: rows.filter(r => r.length === h.length),
             atlanan: rows.filter(r => r.length !== h.length) };
  }

  const basliklar = [...document.querySelectorAll('div, ul')].filter(e => {
    if (!gorunur(e) || e.children.length < 3 || e.children.length > 12) return false;
    const c = [...e.children].map(temiz);
    return c.some(x => /^(hisse|sembol|kod)$/i.test(x)) && c.some(x => /tarih/i.test(x));
  });
  if (!basliklar.length) return null;

  const bas = basliklar[0];
  const h = [...bas.children].map(temiz);
  let kap = bas, rows = [];
  for (let i = 0; i < 3 && kap.parentElement && !rows.length; i++, kap = kap.parentElement) {
    let el = kap.nextElementSibling;
    while (el) {
      const adaylar = el.children.length === h.length ? [el] : [...el.querySelectorAll('*')]
        .filter(x => x.children.length === h.length);
      for (const a of adaylar) {
        if (rows.some(r => r.el.contains(a))) continue;
        rows.push({ el: a, c: [...a.children].map(temiz) });
      }
      el = el.nextElementSibling;
    }
  }
  return { headers: h, rows: rows.map(r => r.c) };
}
"""


# ─── Donusturuculer ──────────────────────────────────────────────────────────
def sade(s: str) -> str:
    s = s.replace("İ", "i").replace("I", "i").lower()
    return s.translate(str.maketrans("çğıöşü", "cgiosu")).strip()


def tarih_cevir(s: str) -> str:
    """Her turlu tarihi GG-AA-YYYY yapar; tarih yoksa bos doner."""
    t = sade(s or "")
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", t)
    if m:
        y, a, g = m.groups()
        return f"{int(g):02d}-{int(a):02d}-{y}"
    m = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", t)
    if m:
        g, a, y = m.groups()
        return f"{int(g):02d}-{int(a):02d}-{y}"
    m = re.search(r"(\d{1,2})\s+([a-z]{3,})\.?\s+(\d{4})", t)
    if m and m.group(2)[:3] in AYLAR:
        g, ay, y = m.groups()
        return f"{int(g):02d}-{AYLAR.index(ay[:3]) + 1:02d}-{y}"
    return ""


def sayi(s: str):
    """'₺1,45', '1.59%', '57,10 M', '9,00 MR' -> float; yoksa None."""
    t = sade(s or "")
    m = re.search(r"-?\d[\d.,]*", t)
    if not m:
        return None
    ham = m.group(0).rstrip(".,")
    if "," in ham:                                        # 1.234,56
        ham = ham.replace(".", "").replace(",", ".")
    elif "%" not in t and re.fullmatch(r"-?\d{1,3}(\.\d{3})+", ham):   # 1.234.567
        ham = ham.replace(".", "")
    n = float(ham)                                        # FVT verimi: 1.59%
    ek = re.match(r"\s*(mr|milyar|mn|milyon|m|bin|b|k)\b", t[m.end():])
    if ek:
        n *= {"mr": 1e9, "milyar": 1e9, "mn": 1e6, "milyon": 1e6, "m": 1e6,
              "bin": 1e3, "b": 1e3, "k": 1e3}[ek.group(1)]
    return n


def tr(n, hane=2) -> str:
    if n is None:
        return ""
    return f"{n:,.{hane}f}".replace(",", "_").replace(".", ",").replace("_", ".")


def sutun(basliklar, *kosul, haric=()):
    for i, h in enumerate(basliklar):
        if all(k in h for k in kosul) and not any(x in h for x in haric):
            return i
    return None


def satir_cevir(tur: str, basliklar: list, satir: list):
    """Tek satiri (sembol, kayit) yapar. Taninmayan sutun duzeninde hata verir."""
    h = [sade(x) for x in basliklar]
    al = lambda i: satir[i] if i is not None else ""

    i_sem = next((i for i, x in enumerate(h) if re.search(r"hisse$|sembol|^kod|^hisse kodu", x)), None)
    i_tar = sutun(h, "tarih")
    if i_sem is None or i_tar is None:
        raise ValueError(f"Hisse/Tarih sutunu yok: {basliklar}")

    m = re.match(r"\s*([A-Z0-9]{3,8})\b", al(i_sem))
    tarih = tarih_cevir(al(i_tar))
    if not m or not tarih:
        return None
    sembol = m.group(1)

    if tur == "temettu":
        i_brut, i_net = sutun(h, "brut"), sutun(h, "net")
        if i_brut is None:
            raise ValueError(f"Brut sutunu yok: {basliklar}")
        i_ver = sutun(h, "verim")
        i_top = sutun(h, "dagitim")
        if i_top is None:
            i_top = sutun(h, "toplam")
        verim, top = sayi(al(i_ver)), sayi(al(i_top))
        return sembol, {
            "Tarih": tarih,
            "Temettü Verim (%)": "" if verim is None else "% " + tr(verim),
            "Hisse Başı Brüt TL": "" if sayi(al(i_brut)) is None else tr(sayi(al(i_brut)), 4) + " ₺",
            "Hisse Başı Net TL": "" if sayi(al(i_net)) is None else tr(sayi(al(i_net)), 4) + " ₺",
            "Toplam Temettü (TL)": "" if top is None else tr(top, 0) + " ₺",
            "Dağıtma Oranı (%)": "",
        }

    sutunlar = {
        "Bedelli Oran (%)": sutun(h, "bedelli"),
        "Tahsisli Oran (%)": sutun(h, "tahsisli"),
        "Bedelsiz IK Oran (%)": sutun(h, "bedelsiz", haric=("temett", "kar pay")),
        "Bedelsiz Temettü Oran (%)": next(
            (i for i, x in enumerate(h)
             if ("temett" in x or "kar pay" in x) and ("bedelsiz" in x or "oran" in x)), None),
    }
    kayit = {"Tarih": tarih, "Bölünme Sonrası Sermaye (TL)": ""}
    i_son = sutun(h, "sermaye", haric=("oran", "tur", "tip", "onceki", "mevcut", "artir"))
    kayit["Bölünme Sonrası Sermaye (TL)"] = al(i_son)

    if any(v is not None for v in sutunlar.values()):
        for ad, i in sutunlar.items():
            n = sayi(al(i))
            kayit[ad] = tr(n) if n else ""
    else:
        # "Tur" + "Oran" duzeni
        i_tur = sutun(h, "tur")
        if i_tur is None:
            i_tur = sutun(h, "tip")
        i_oran = sutun(h, "oran")
        if i_tur is None or i_oran is None:
            raise ValueError(f"Sermaye sutunlari taninmadi: {basliklar}")
        t = sade(al(i_tur))
        ad = ("Tahsisli Oran (%)" if "tahsisli" in t
              else "Bedelli Oran (%)" if "bedelli" in t
              else "Bedelsiz Temettü Oran (%)" if ("temett" in t or "kar pay" in t)
              else "Bedelsiz IK Oran (%)" if ("bedelsiz" in t or "ic kaynak" in t)
              else None)
        if ad is None:
            raise ValueError(f"Bilinmeyen sermaye artirimi turu: {al(i_tur)}")
        for k in sutunlar:
            kayit[k] = ""
        n = sayi(al(i_oran))
        kayit[ad] = tr(n) if n else ""
    return sembol, kayit


# ─── Sayfa gezinme ───────────────────────────────────────────────────────────
async def bekle(page: Page):
    """Liste degismeyi birakana kadar bekler."""
    try:
        await page.wait_for_load_state("networkidle", timeout=10000)
    except Exception:
        pass
    onceki = None
    for _ in range(15):
        await page.wait_for_timeout(800)
        simdi = await page.evaluate("() => document.body.innerText")
        if simdi == onceki and "Yukleniyor" not in simdi and "Yükleniyor" not in simdi:
            return
        onceki = simdi


async def tikla(page: Page, desen: str, zorunlu=True) -> bool:
    hedef = page.get_by_text(re.compile(rf"^\s*(?:{desen})\s*(?:\(\d+\))?\s*$"))
    for i in range(await hedef.count()):
        if await hedef.nth(i).is_visible():
            await hedef.nth(i).click()
            await bekle(page)
            return True
    if zorunlu:
        raise RuntimeError(f"Sayfada bulunamadi: {desen}")
    return False


async def tablo_oku(page: Page):
    """Tum satirlari okur; sayfalama / sonsuz kaydirma varsa sonuna kadar gider."""
    basliklar, satirlar, atlanan = [], Counter(), set()
    for _ in range(200):
        t = await page.evaluate(TABLO_JS)
        if not t:
            break
        basliklar = t["headers"]
        onceki = sum(satirlar.values())
        # |= : ayni ekrandaki birebir ayni satirlar ayri ayri sayilir,
        # kaydirmada tekrar okunanlar ise ikinci kez eklenmez
        satirlar |= Counter(tuple(r) for r in t["rows"])
        atlanan.update(tuple(r) for r in t.get("atlanan", []))
        await page.mouse.wheel(0, 20000)
        if not await tikla(page, "Daha Fazla(?: Göster| Yükle)?|Sonraki", zorunlu=False):
            await page.wait_for_timeout(700)
            if sum(satirlar.values()) == onceki:
                break
    for r in atlanan:
        print("  Sutun sayisi uymayan satir:", list(r), flush=True)
    return basliklar, [list(r) for r in satirlar.elements()]


async def kazi() -> tuple:
    veri = {tur: {} for tur in SEKMELER}
    yakalanan = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1440, "height": 2000}, locale="tr-TR",
            timezone_id="Europe/Istanbul")
        page = await context.new_page()

        async def yakala(r):
            if "json" in r.headers.get("content-type", ""):
                try:
                    yakalanan.append({"url": r.url, "govde": (await r.text())[:20000]})
                except Exception:
                    pass
        page.on("response", yakala)

        try:
            await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            await page.get_by_text(re.compile(r"^\s*20\d\d\s*$")).first.wait_for(timeout=45000)
            await bekle(page)

            yillar = sorted({int(x.strip()) for x in
                             await page.get_by_text(re.compile(r"^\s*20\d\d\s*$")).all_inner_texts()
                             if x.strip()}, reverse=True)
            print("Yil sekmeleri:", yillar, flush=True)

            for yil in yillar:
                for tur, sekme in SEKMELER.items():
                    await tikla(page, str(yil))
                    await tikla(page, sekme)
                    for durum in DURUMLAR:
                        var = await tikla(page, durum, zorunlu=False)
                        govde = await page.evaluate("() => document.body.innerText")
                        m = re.search(rf"{durum}\s*\((\d+)\)", govde)
                        beklenen = int(m.group(1)) if m else None
                        basliklar, satirlar = await tablo_oku(page)
                        if beklenen == 0:
                            satirlar = []
                        print(f"{yil} {tur} {durum}: {len(satirlar)} satir"
                              f" (beklenen: {beklenen})", flush=True)
                        eksik = (beklenen or 0) - len(satirlar)
                        if eksik > 0:
                            # 1-2 satirlik fark tum guncellemeyi durdurmasin
                            if eksik > max(2, beklenen // 100):
                                raise RuntimeError(f"Eksik satir: {yil} {tur} {durum}")
                            print(f"  UYARI: {eksik} satir eksik, devam ediliyor", flush=True)
                        for s in satirlar:
                            sonuc = satir_cevir(tur, basliklar, s)
                            if sonuc:
                                sembol, kayit = sonuc
                                anahtar = json.dumps(kayit, sort_keys=True)
                                veri[tur].setdefault(sembol, {})[anahtar] = kayit
                        if not var:
                            break   # bu sekmede durum dugmesi yok
        except Exception:
            DEBUG_DIR.mkdir(exist_ok=True)
            await page.screenshot(path=str(DEBUG_DIR / "ekran.png"), full_page=True)
            (DEBUG_DIR / "sayfa.html").write_text(await page.content(), encoding="utf-8")
            (DEBUG_DIR / "api.json").write_text(
                json.dumps(yakalanan, ensure_ascii=False, indent=2), encoding="utf-8")
            raise
        finally:
            await browser.close()

    return veri, yillar


# ─── Eski veriyle birlestirme ────────────────────────────────────────────────
def yil_of(kayit) -> int:
    t = tarih_cevir(kayit.get("Tarih", ""))
    return int(t[-4:]) if t else 0


def birlestir(eski: list, veri: dict, yillar: list) -> list:
    ilk_yil = min(yillar)
    eski_map = {s["sembol"]: s for s in eski}

    for tur in veri:
        yeni_adet = sum(len(v) for v in veri[tur].values())
        eski_adet = sum(1 for s in eski for r in s.get(tur, []) if yil_of(r) >= ilk_yil)
        print(f"{tur}: FVT {yeni_adet} | eski dosyada {ilk_yil}+ {eski_adet}")
        if not yeni_adet or yeni_adet < eski_adet * MIN_ORAN:
            raise RuntimeError(f"{tur} verisi supheli derecede az, JSON degistirilmedi")

    semboller = sorted(set(eski_map).union(*veri.values()))
    sonuc = []
    for sembol in semboller:
        e = eski_map.get(sembol, {})
        hisse = {"sembol": sembol}
        for tur in veri:
            yeni = list(veri[tur].get(sembol, {}).values())
            onceki = {r.get("Tarih"): r for r in e.get(tur, [])}
            # FVT'de olmayan alanlari eski kayittan tamamla
            for r in yeni:
                o = onceki.get(r["Tarih"], {})
                for alan in ("Dağıtma Oranı (%)", "Bölünme Sonrası Sermaye (TL)"):
                    if alan in r and not r[alan]:
                        r[alan] = o.get(alan, "")
                # FVT 2 haneye yuvarliyor: eski deger uyusuyorsa hassas olani koru
                for alan, pay in (("Hisse Başı Brüt TL", 0.0051),
                                  ("Hisse Başı Net TL", 0.0051),
                                  ("Toplam Temettü (TL)", None)):
                    yeni_n, eski_n = sayi(r.get(alan)), sayi(o.get(alan))
                    if yeni_n is None or eski_n is None:
                        continue
                    if abs(yeni_n - eski_n) <= (pay or abs(yeni_n) * 0.005):
                        r[alan] = o[alan]
            arsiv = [r for r in e.get(tur, []) if 0 < yil_of(r) < ilk_yil]
            hisse[tur] = sorted(yeni + arsiv, reverse=True,
                                key=lambda r: tarih_cevir(r["Tarih"]).split("-")[::-1])
        # Cekilmeyen turlerdeki eski kayitlar oldugu gibi kalir
        for tur in ("temettu", "sermaye_artirimi"):
            hisse.setdefault(tur, e.get(tur, []))
        hisse["hata"] = None
        sonuc.append(hisse)
    return sonuc


async def main():
    yol = Path(CIKTI_JSON)
    eski = json.loads(yol.read_text(encoding="utf-8")) if yol.exists() else []
    veri, yillar = await kazi()
    sonuc = birlestir(eski, veri, yillar)
    gecici = yol.with_suffix(".tmp")
    gecici.write_text(json.dumps(sonuc, ensure_ascii=False, indent=2), encoding="utf-8")
    gecici.replace(yol)
    print(f"'{CIKTI_JSON}' yazildi -- {len(sonuc)} sembol.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as hata:
        print("HATA:", hata)
        sys.exit(1)
