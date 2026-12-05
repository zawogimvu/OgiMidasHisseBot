from datetime import datetime

from midas_atlas import calc_net_pnl, get_tradable_cash_tl


def run_six_agents_council(
    ajanlar: list,
    snapshot: dict,
    portfoy: dict,
    risk: dict,
    top_candidates: list | None = None,
    all_candidates: list | None = None,
    held_summaries: list | None = None,
    teknik_puan: int | None = None,
) -> tuple[list[dict], dict]:
    """6 yerleşik Borsa & Fon ajanı: kendi tahminlerine göre alım-satım, en düşük zarar (%2 SL), %50 kâr koruma ve haftalık 2x hedefle karar verir."""
    sembol = snapshot["sembol"]
    varlik_tipi = snapshot.get("varlik_tipi", "HİSSE")
    fiyat = float(snapshot["son_fiyat"])
    rsi = snapshot.get("rsi14", 50.0)
    ema9 = snapshot.get("ema9", fiyat)
    ema21 = snapshot.get("ema21", fiyat)
    ema_kesisim = snapshot.get("ema_kesisim", "YOK")
    sma20 = snapshot.get("sma20")
    sma50 = snapshot.get("sma50")
    macd = snapshot.get("macd", 0.0)
    macd_sinyal = snapshot.get("macd_sinyal", 0.0)
    bb_alt = snapshot.get("bb_alt")
    bb_ust = snapshot.get("bb_ust")
    destek = snapshot.get("son_20g_destek", round(fiyat * 0.95, 2))
    direnc = snapshot.get("son_20g_direnc", round(fiyat * 1.06, 2))
    degisim = snapshot.get("gunluk_degisim_yuzde", 0.0)
    bes_gun_deg = snapshot.get("bes_gunluk_degisim_yuzde", 0.0)
    hacim = snapshot.get("hacim", 0)
    ort_hacim = snapshot.get("ort_hacim_20", 0)
    bist100_ozet = snapshot.get("bist100_ozet", "Takip")

    toplam_nakit = float(portfoy.get("nakit_tl", 0.0))
    korunan_kasa = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    nakit = get_tradable_cash_tl(portfoy)
    baslangic_bakiye = float(portfoy.get("haftalik_baslangic_bakiye_tl") or toplam_nakit)
    carpan = float(risk.get("haftalik_hedef_carpan", 2.0))
    haftalik_hedef = round(baslangic_bakiye * carpan, 2)
    haftalik_kar = float(portfoy.get("haftalik_gerceklesen_kar_tl", 0.0))
    kalan_hedef = max(0.0, round(haftalik_hedef - haftalik_kar, 2))

    bakiye_kaynak = portfoy.get("bakiye_kaynak", "Yerel")
    bakiye_son_teyit = portfoy.get("bakiye_son_teyit", "")
    teyit_bilgi = f"{bakiye_kaynak}, {bakiye_son_teyit}" if bakiye_son_teyit else bakiye_kaynak
    acik_emirler = portfoy.get("acik_emirler", []) or []
    bloke_tl = sum(float(e.get("tutar_tl", 0.0) or 0.0) for e in acik_emirler)
    bloke_bilgi = (
        f" (Bekleyen {len(acik_emirler)} emirde ~{bloke_tl:,.2f} TL bloke)"
        if acik_emirler
        else ""
    )

    pozisyonlar = portfoy.get("pozisyonlar", {})
    poz = pozisyonlar.get(sembol, {"lot": 0, "maliyet": 0.0})
    eldeki_lot = int(float(poz.get("lot", 0)))
    eldeki_maliyet = float(poz.get("maliyet", 0.0))

    max_islem_tl = float(risk.get("max_islem_tl", 100000.0))
    max_tek_hisse_pct = float(risk.get("max_tek_hisse_yuzde", 35.0))
    min_puan = int(risk.get("min_teknik_puan", 68))
    sl_pct = float(risk.get("varsayilan_stop_loss_yuzde", 2.0))
    baz_tp_pct = float(risk.get("varsayilan_take_profit_yuzde", 3.5))
    koruma_pct = float(risk.get("kar_koruma_yuzde", 50.0))
    kom_pct = float(risk.get("komisyon_yuzde", 0.20))
    iz_suren = bool(risk.get("iz_suren_stop_aktif", True))

    # --- 1. ZARAR POTANSİYELİNİ EN DÜŞÜKTE TUTMAK İÇİN RİSK ANALİZİ ---
    olumsuzlar = []
    if rsi > 62:
        olumsuzlar.append(f"RSI({rsi}) aşırı alım sınırında, geri çekilme riski var")
    if ema9 < ema21:
        olumsuzlar.append(f"EMA9({ema9}) < EMA21({ema21}), kısa vadeli trend zayıf")
    if macd < macd_sinyal:
        olumsuzlar.append(f"MACD({macd}) < Sinyal({macd_sinyal}), satıcı baskısı sürüyor")
    if direnc > 0 and fiyat > 0 and ((direnc - fiyat) / fiyat) * 100 < 2.0:
        olumsuzlar.append(f"Fiyat 20G dirence ({direnc} TL) çok yakın, yukarı marj dar")
    if ort_hacim > 0 and hacim < ort_hacim * 0.85:
        olumsuzlar.append("Hacim 20 günlük ortalamanın altında")
    if not olumsuzlar:
        olumsuzlar.append("Belirgin teknik bozulma yok, zarar riski düşük")

    # --- 2. GÜÇLÜ YÖNLER ---
    iyiler = []
    if ema9 > ema21 or ema_kesisim == "YUKARI":
        iyiler.append(f"EMA9({ema9}) > EMA21({ema21}) yükseliş trendi")
    if macd > macd_sinyal:
        iyiler.append(f"MACD({macd}) > Sinyal({macd_sinyal}) alıcı desteği")
    if 32 <= rsi <= 58:
        iyiler.append(f"RSI({rsi}) düşük riskli alım bandında")
    if ort_hacim > 0 and hacim >= ort_hacim:
        iyiler.append("Hacim ortalamanın üzerinde")
    if destek > 0 and fiyat > 0 and ((fiyat - destek) / fiyat) * 100 <= 4.5:
        iyiler.append(f"20G desteğe ({destek} TL) yakın güvenli taban")
    if not iyiler:
        iyiler.append(f"20G direnç ({direnc} TL) bölgesine tepki potansiyeli")

    # Ajanların kendi tahminine göre dinamik kâr hedefi
    potansiyel_yukari = ((direnc - fiyat) / fiyat) * 100 if fiyat > 0 and direnc > fiyat else baz_tp_pct
    ajan_tahmin_tp = round(max(2.0, potansiyel_yukari * 0.85), 2)

    # --- RİSK EN DÜŞÜK & AJAN TAHMİNLİ KARAR MANTIĞI ---
    karar = "BEKLE"
    lot = 0
    gerekce = ""
    is_favori_gumus = (sembol == "GMSTR")
    etkin_tavan_pct = max(max_tek_hisse_pct, 75.0) if (is_favori_gumus and ajan_tahmin_tp >= 3.0) else max_tek_hisse_pct
    hisse_butce_tavan = min(nakit, max_islem_tl) if max_islem_tl > 0 else nakit
    bolunmus_butce = round(min(hisse_butce_tavan, max(fiyat, nakit * (etkin_tavan_pct / 100.0))), 2)
    etkin_butce = bolunmus_butce if nakit >= 150.0 else hisse_butce_tavan

    if eldeki_lot > 0 and eldeki_maliyet > 0:
        pnl = calc_net_pnl(eldeki_maliyet, fiyat, eldeki_lot, kom_pct)
        kar_zarar_pct = pnl["net_kar_pct"]
        zayiflama_var = (rsi > 62) or (ema9 < ema21) or (macd < macd_sinyal)
        if kar_zarar_pct >= ajan_tahmin_tp:
            karar = "SAT"
            lot = eldeki_lot
            gerekce = f"Eldeki {sembol} ({varlik_tipi}) komisyon sonrası net +%{kar_zarar_pct:.2f} (₺{pnl['net_kar_tl']:+,.2f}) ile ajan tahmin hedefine (+%{ajan_tahmin_tp:.1f}) ulaştı."
        elif 0.35 <= kar_zarar_pct < ajan_tahmin_tp and zayiflama_var:
            karar = "SAT"
            lot = eldeki_lot
            gerekce = f"Ajan Tahmin Kararı: {sembol} komisyon sonrası net +%{kar_zarar_pct:.2f} kârda ve teknik yavaşlama görüldü; kârı koruyup haftalık 2x hedef için nakde geçiyoruz."
        elif kar_zarar_pct <= -sl_pct:
            karar = "SAT"
            lot = eldeki_lot
            gerekce = f"Eldeki {sembol} net %{kar_zarar_pct:.2f} ile sıkı -%{sl_pct} Stop-Loss sınırına geldi; zarar en düşükte kesiliyor."
        else:
            karar = "BEKLE"
            gerekce = f"Eldeki {sembol} net %{kar_zarar_pct:+.2f} ile izleniyor (Ajan Tahmini: +%{ajan_tahmin_tp:.1f} / Stop: -%{sl_pct:.0f})."
    else:
        hedef_lot = int(etkin_butce // fiyat) if fiyat > 0 and etkin_butce <= nakit else 0
        puan_ok = True if teknik_puan is None else (teknik_puan >= min_puan)
        ciddi_risk_sayisi = len([o for o in olumsuzlar if "zarar riski düşük" not in o])

        if hedef_lot <= 0:
            karar = "BEKLE"
            lot = 0
            gerekce = f"Aktif trade bakiyesi ({nakit:.2f} TL) 1 lot {sembol} ({fiyat} TL) için yetersiz."
        elif not puan_ok:
            karar = "BEKLE"
            lot = 0
            gerekce = f"ZARAR KORUMA VETO: {sembol} teknik puanı ({teknik_puan}) güvenli eşik ({min_puan}) altında; sermaye korunuyor."
        elif ciddi_risk_sayisi >= 2 or rsi > 62:
            karar = "BEKLE"
            lot = 0
            gerekce = f"ZARAR KORUMA VETO: {sembol} için {ciddi_risk_sayisi} risk / RSI={rsi}; daha düşük riskli giriş bekleniyor."
        else:
            karar = "AL"
            lot = hedef_lot
            ayrilan_tutar = round(lot * fiyat, 2)
            kalan_nakit = round(nakit - ayrilan_tutar, 2)
            fav_not = " [FAVORİ GÜMÜŞ FONU — Yüksek kâr tahminiyle tavan aşıldı]" if (is_favori_gumus and etkin_tavan_pct > max_tek_hisse_pct) else ""
            gerekce = (
                f"Düşük risk & çeşitlendirme{fav_not}: Aktif bakiyenin ({nakit:.2f} TL) %{etkin_tavan_pct:.0f} tavanıyla "
                f"{lot} adet {sembol} ({varlik_tipi}, {ayrilan_tutar:.2f} TL) ayrıldı; {kalan_nakit:.2f} TL yedek bırakıldı."
            )

    stop_loss = round(fiyat * (1 - sl_pct / 100.0), 2)
    take_profit = round(fiyat * (1 + ajan_tahmin_tp / 100.0), 2)

    havuz = all_candidates or top_candidates or []
    diger_adaylar = [c for c in havuz if str(c.get("Hisse", "")).upper() != sembol]
    uygun_diger = [c for c in diger_adaylar if c.get("Bütçeye Uygun") == "Evet"][:4]

    aday_tartisma = ""
    if uygun_diger:
        parca = ", ".join(
            f"{c['Hisse']} [{c.get('Tip', 'HİSSE')}] (₺{c['Fiyat (TL)']}, Puan: {c['Teknik Puan']})"
            for c in uygun_diger
        )
        aday_tartisma = f" Bütçeye uygun diğer güçlü hisse/fonlar: {parca}."

    portfoy_metin = ""
    if held_summaries:
        portfoy_metin = " Eldeki hisse/fonlar: " + " | ".join(held_summaries) + "."
    elif pozisyonlar:
        aktif_p = [f"{k} ({v['lot']} adet @ {v['maliyet']} TL)" for k, v in pozisyonlar.items() if float(v.get("lot", 0)) > 0]
        if aktif_p:
            portfoy_metin = " Eldeki hisse/fonlar: " + ", ".join(aktif_p) + "."

    if top_candidates and len(top_candidates) >= 2:
        c1, c2 = top_candidates[0], top_candidates[1]
        ozel_tahmin = (
            f"Çeşitlendirme için **{c1['Hisse']}** (₺{c1['Fiyat (TL)']}, Puan: {c1['Teknik Puan']}) yanında "
            f"**{c2['Hisse']}** (₺{c2['Fiyat (TL)']}, Puan: {c2['Teknik Puan']}) da yüksek potansiyelle izleniyor."
        )
    else:
        ozel_tahmin = (
            f"**{sembol}** için ajan tahmini: **+%{ajan_tahmin_tp}** (**{take_profit} TL**), "
            f"en düşük zarar stopu **-%{sl_pct}** (**{stop_loss} TL**)."
        )

    sma_txt = f"SMA20={sma20}, SMA50={sma50}" if sma20 and sma50 else "SMA verisi oluşuyor"
    bb_txt = f"Bollinger=[{bb_alt} - {bb_ust} TL]" if bb_alt and bb_ust else ""
    hacim_oran = round((hacim / ort_hacim), 2) if ort_hacim > 0 else 1.0

    saat_str = datetime.now().strftime("%H:%M:%S")
    sohbet = [
        {
            "saat": saat_str,
            "ajan_ad": "1. Borsa & Fon Temel Analisti",
            "mesaj": (
                f"BIST 100: **{bist100_ozet}**. Öne çıkan **{sembol}** ({varlik_tipi}, ₺{fiyat}) için "
                f"riskler: **{' ; '.join(olumsuzlar)}**.{aday_tartisma}"
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "2. Teknik Analiz & Tahmin Uzmanı",
            "mesaj": (
                f"**{sembol}** teknik görünüm: RSI(14)=**{rsi}**, EMA9=**{ema9}** / EMA21=**{ema21}** ({ema_kesisim}), "
                f"MACD=**{macd}** (Sinyal: {macd_sinyal}), {sma_txt} {bb_txt}. "
                f"20G Destek=**{destek} TL**, Direnç=**{direnc} TL**. Güçlü yönler: **{' ; '.join(iyiler)}**."
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "3. Momentum & Risk Katalizör Analisti",
            "mesaj": (
                f"**{sembol}** günlük **%{degisim:+.2f}**, 5G **%{bes_gun_deg:+.2f}**; hacim ortalamanın **{hacim_oran}x** katı. "
                + (
                    f"Diğer adaylardan **{uygun_diger[0]['Hisse']}** (%{uygun_diger[0].get('Günlük (%)', 0):+.2f}) "
                    f"ve **{uygun_diger[1]['Hisse']}** (%{uygun_diger[1].get('Günlük (%)', 0):+.2f}) da taranıyor."
                    if len(uygun_diger) >= 2
                    else "Sıkı zarar korumasıyla limit emre uygun."
                )
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "4. Haftalık 2x Strateji Ajanı",
            "mesaj": (
                f"Haftalık **2x Kâr Hedefi** (Başlangıç: ₺{baslangic_bakiye:,.0f} → Hedef Kâr: **₺{haftalik_hedef:,.0f}** | "
                f"Kazanılan: ₺{haftalik_kar:,.2f} | Kalan: **₺{kalan_hedef:,.2f}**). "
                f"**{sembol}** tahminimiz: **+%{ajan_tahmin_tp}** (**{take_profit} TL**). İz Süren Stop: **{'Aktif' if iz_suren else 'Kapalı'}**.{portfoy_metin} "
                f"Strateji: **{karar}**."
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "5. Risk & Kasa Koruma Denetçisi (%2 SL / %50 Koruma)",
            "mesaj": (
                f"Toplam Nakit: **₺{toplam_nakit:,.2f}** | Korunan Kâr (%50): **₺{korunan_kasa:,.2f}** | "
                f"Aktif Trade: **₺{nakit:,.2f}** (*{teyit_bilgi}*){bloke_bilgi}. "
                f"Eldeki {sembol}: **{eldeki_lot} adet**. İşlem: **{lot} adet**, Stop: **{stop_loss} TL (-%{sl_pct})**. {gerekce}"
            ),
        },
        {
            "saat": saat_str,
            "ajan_ad": "6. Baş Koordinatör (Midas Emir & Tahmin)",
            "mesaj": (
                f"Konsey kararı: **{sembol} ({varlik_tipi}) → {karar}** ({lot} adet @ {fiyat} TL). "
                f"Haftalık 2x hedefine kalan: **₺{kalan_hedef:,.2f}**.\n\n"
                f"💡 **Tahminimiz:** {ozel_tahmin}"
            ),
        },
    ]

    karar_json = {
        "karar": karar,
        "lot": int(lot),
        "fiyat": float(fiyat),
        "stop_loss": float(stop_loss),
        "take_profit": float(take_profit),
        "dinamik_hedef_yuzde": float(ajan_tahmin_tp),
        "guven_skoru": 85 if karar in ["AL", "SAT"] else 68,
        "gerekce": gerekce,
        "ozel_tahmin": ozel_tahmin,
    }
    return sohbet, karar_json


def analyze_held_positions_council(
    held_snapshots: list[dict],
    portfoy: dict,
    risk: dict,
    top_scan: list[dict] | None = None,
) -> list[dict]:
    """Giriş yapıldığında önce eldeki hisse/fonları tarar, haftalık 2x hedef ve bakiye durumunu teyit eder."""
    saat = datetime.now().strftime("%H:%M:%S")
    toplam_nakit = float(portfoy.get("nakit_tl", 0.0))
    korunan_kasa = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    aktif_trade = get_tradable_cash_tl(portfoy)
    baslangic = float(portfoy.get("haftalik_baslangic_bakiye_tl") or toplam_nakit)
    carpan = float(risk.get("haftalik_hedef_carpan", 2.0))
    haftalik_hedef = round(baslangic * carpan, 2)
    haftalik_kar = float(portfoy.get("haftalik_gerceklesen_kar_tl", 0.0))
    kalan_hedef = max(0.0, round(haftalik_hedef - haftalik_kar, 2))

    bakiye_kaynak = portfoy.get("bakiye_kaynak", "Yerel")
    acik_emirler = portfoy.get("acik_emirler", []) or []
    bloke_tl = sum(float(e.get("tutar_tl", 0.0) or 0.0) for e in acik_emirler)
    sl_pct = float(risk.get("varsayilan_stop_loss_yuzde", 2.0))
    tp_pct = float(risk.get("varsayilan_take_profit_yuzde", 3.5))
    kom_pct = float(risk.get("komisyon_yuzde", 0.20))

    bekleyen_txt = (
        "Bekleyen açık emirler: " + ", ".join(
            f"{e.get('sembol')} {e.get('yon')} {e.get('adet')} adet @ {e.get('fiyat')} TL" for e in acik_emirler
        ) + f" (Toplam bloke: ~{bloke_tl:,.2f} TL)."
        if acik_emirler
        else "Midas'ta bekleyen açık emir bulunmuyor."
    )

    if not held_snapshots:
        aday_txt = ""
        if top_scan:
            aday_txt = " Öne çıkan hisse/fonlar: " + ", ".join(
                f"{r.get('Hisse')} [{r.get('Tip', 'HİSSE')}] (₺{r.get('Fiyat (TL)')}, Puan: {r.get('Teknik Puan')})" for r in top_scan[:4]
            ) + "."
        return [
            {
                "saat": saat,
                "ajan_ad": "5. Risk & Kasa Koruma Denetçisi (Açılış Teyidi)",
                "mesaj": (
                    f"Midas oturumu aktif. Toplam Nakit: **₺{toplam_nakit:,.2f}** (*{bakiye_kaynak}*), "
                    f"Korunan Kâr (%50): **₺{korunan_kasa:,.2f}**, Aktif Trade: **₺{aktif_trade:,.2f}**. "
                    f"{bekleyen_txt} Eldeki açık hisse/fon: **0**."
                ),
            },
            {
                "saat": saat,
                "ajan_ad": "6. Baş Koordinatör (Haftalık 2x Hedef Başlangıcı)",
                "mesaj": (
                    f"6 ajan Borsa & Fon nöbetinde! Haftalık 2x kâr hedefi: **₺{haftalik_hedef:,.0f}** "
                    f"(Kalan: **₺{kalan_hedef:,.2f}**). Zarar sınırı **-%{sl_pct:.0f}**.{aday_txt}"
                ),
            },
        ]

    satirlar = []
    aksiyon_gereken = []
    for item in held_snapshots:
        kod = item["sembol"]
        lot = item["lot"]
        mal = item["maliyet"]
        guncel = item["guncel_fiyat"]
        pnl = calc_net_pnl(mal, guncel, lot, kom_pct)
        kz = pnl["net_kar_pct"]
        rsi = item.get("rsi14", 50.0)
        satirlar.append(
            f"**{kod}** ({lot} adet, maliyet {mal} → güncel {guncel} TL, Net K/Z: **%{kz:+.2f}** / ₺{pnl['net_kar_tl']:+,.2f}, RSI: {rsi})"
        )
        if kz >= tp_pct:
            aksiyon_gereken.append(f"{kod} kâr hedefine ulaştı -> SAT")
        elif kz <= -sl_pct:
            aksiyon_gereken.append(f"{kod} -%{sl_pct:.0f} Stop-Loss sınırında -> SAT")
        else:
            aksiyon_gereken.append(f"{kod} izlemede (Stop: -%{sl_pct:.0f})")

    return [
        {
            "saat": saat,
            "ajan_ad": "1. & 2. Borsa & Fon Analizi (Eldeki Pozisyonlar)",
            "mesaj": "Eldeki hisse/fonlar tarandı: " + " | ".join(satirlar),
        },
        {
            "saat": saat,
            "ajan_ad": "5. Risk & Kasa Koruma Denetçisi",
            "mesaj": (
                f"Aktif Trade: **₺{aktif_trade:,.2f}** | Korunan Kâr (%50): **₺{korunan_kasa:,.2f}** | "
                f"Haftalık 2x Hedefe Kalan: **₺{kalan_hedef:,.2f}**. {bekleyen_txt}"
            ),
        },
        {
            "saat": saat,
            "ajan_ad": "6. Baş Koordinatör (Portföy Özeti)",
            "mesaj": "Ajanlar eldeki hisse/fonları değerlendirdi: " + " ; ".join(aksiyon_gereken) + ".",
        },
    ]


def generate_human_research_discussion(
    scan_records: list[dict],
    portfoy: dict,
    risk: dict,
) -> list[dict]:
    """Ajanlar alım yapmadığı sırada bile hisse & fonları taramaya devam edip aralarında konuşur; yüksek potansiyelde hamle önerir."""
    import random
    saat = datetime.now().strftime("%H:%M:%S")
    pozlar = portfoy.get("pozisyonlar") or {}
    eldeki = [k for k, v in pozlar.items() if float(v.get("lot", 0) or 0) > 0]
    baslangic = float(portfoy.get("haftalik_baslangic_bakiye_tl") or portfoy.get("nakit_tl", 0.0))
    carpan = float(risk.get("haftalik_hedef_carpan", 2.0))
    haftalik_hedef = round(baslangic * carpan, 2)
    haftalik_kar = float(portfoy.get("haftalik_gerceklesen_kar_tl", 0.0))
    kalan_hedef = max(0.0, round(haftalik_hedef - haftalik_kar, 2))

    adaylar = [r for r in (scan_records or []) if str(r.get("Hisse", "")).upper() not in eldeki]
    if not adaylar:
        adaylar = list(scan_records or [])[:3]
    if not adaylar:
        return []

    c1 = adaylar[0]
    c2 = adaylar[1] if len(adaylar) > 1 else c1
    s1, t1, p1, f1, pot1 = c1.get("Hisse", "THYAO"), c1.get("Tip", "HİSSE"), c1.get("Teknik Puan", 75), c1.get("Fiyat (TL)", 0), c1.get("Potansiyel (%)", 4.0)
    s2, t2, p2, g2 = c2.get("Hisse", "GLDTR"), c2.get("Tip", "FON"), c2.get("Teknik Puan", 72), c2.get("Günlük (%)", 1.0)

    eldeki_txt = f"Eldeki **{', '.join(eldeki)}** pozisyonlarını izlerken " if eldeki else "Alım fırsatı kollarken "
    girisler = [
        f"{eldeki_txt}tüm hisse ve fonları yeniden taradım; **{s1}** ({t1}, ₺{f1}, Puan: {p1}) +%{pot1} potansiyelle öne çıkıyor.",
        f"Arkadaşlar **{s1}** ({t1}, ₺{f1}) tarafında güçlü alıcı hacmi yakaladım (Puan: **{p1}**); zarar riski düşük görünüyor.",
    ]
    yanitlar_str = [
        f"Haklısın, **{s2}** ({t2}, Puan: {p2}, Günlük: %{g2:+.2f}) da çok sağlam duruyor. Haftalık 2x hedefimiz için (kalan **₺{kalan_hedef:,.0f}**) yüksek potansiyel gördüğümüzde hemen hamle yapalım!",
        f"Katılıyorum, **{s1}** ve **{s2}** ikilisi zararı düşük tutup kârı büyütecek yapıda. Fırsat olgunlaştığı anda pozisyon alıyoruz.",
    ]
    return [
        {
            "saat": saat,
            "ajan_ad": "2. Teknik Analiz & Tahmin Uzmanı",
            "mesaj": random.choice(girisler),
        },
        {
            "saat": saat,
            "ajan_ad": "4. Haftalık 2x Strateji Ajanı",
            "mesaj": random.choice(yanitlar_str),
        },
    ]


def handle_patron_message(
    mesaj: str,
    portfoy: dict,
    risk: dict,
    izleme_listesi: list,
    snapshot: dict | None = None,
    tarama_ozet: list | None = None,
) -> dict:
    """Patronun verdiği Borsa/Fon emirlerini veya sorularını anlar; doğal yanıt ve aksiyon üretir."""
    import re as _re

    ham = (mesaj or "").strip()
    kucuk = ham.lower()
    toplam_nakit = float(portfoy.get("nakit_tl", 0.0))
    korunan_kasa = float(portfoy.get("korunan_kar_kasasi_tl", 0.0))
    nakit = get_tradable_cash_tl(portfoy)
    baslangic = float(portfoy.get("haftalik_baslangic_bakiye_tl") or toplam_nakit)
    carpan = float(risk.get("haftalik_hedef_carpan", 2.0))
    haftalik_hedef = round(baslangic * carpan, 2)
    haftalik_kar = float(portfoy.get("haftalik_gerceklesen_kar_tl", 0.0))
    kalan_hedef = max(0.0, round(haftalik_hedef - haftalik_kar, 2))

    bakiye_kaynak = portfoy.get("bakiye_kaynak", "Yerel")
    bakiye_son_teyit = portfoy.get("bakiye_son_teyit", "")
    teyit_etiket = f"{bakiye_kaynak}, {bakiye_son_teyit}" if bakiye_son_teyit else bakiye_kaynak
    pozisyonlar = portfoy.get("pozisyonlar", {})
    sl_pct = float(risk.get("varsayilan_stop_loss_yuzde", 2.0))
    tp_pct = float(risk.get("varsayilan_take_profit_yuzde", 3.5))

    sembol = None
    taranan_kodlar = {str(r.get("Hisse", "")).upper() for r in (tarama_ozet or []) if r.get("Hisse")}
    bilinen = {s.upper() for s in izleme_listesi} | {k.upper() for k in pozisyonlar.keys()} | taranan_kodlar
    stop_kelimeler = {"AL", "SAT", "ADET", "LOT", "YAP", "OLSUN", "DUR", "AC", "KAPAT", "MIDAS", "OTOPILOT", "KAR", "ZARAR", "STOP", "HEDEF"}
    tokens = _re.findall(r"[A-Z0-9]{3,6}", ham.upper())
    for tok in tokens:
        if tok in bilinen:
            sembol = tok
            break
    if not sembol:
        for tok in tokens:
            if tok not in stop_kelimeler and tok.isalpha() and 4 <= len(tok) <= 6:
                sembol = tok
                break

    trade_words = {"al", "alalım", "alalim", "satın", "sat", "satalım", "satalim", "boz", "çık"}
    if not sembol and trade_words.intersection(_re.findall(r"\b\w+\b", kucuk)):
        return {"aksiyon": None, "yanitlar": [{"ajan_ad": "6. Baş Koordinatör",
                "mesaj": "Emir için hisse veya fon kodunu açıkça yazın (Örn: 'THYAO 2 adet al', 'GLDTR al', 'PETKM sat')."}]}
    if not sembol and snapshot:
        sembol = snapshot.get("sembol")

    m_lot = _re.search(r"(\d+)\s*(?:adet|lot|tane)", kucuk)
    istenen_lot = int(m_lot.group(1)) if m_lot else None
    if istenen_lot == 0:
        return {"aksiyon": None, "yanitlar": [{"ajan_ad": "6. Baş Koordinatör",
                "mesaj": "Emir adedi sıfırdan büyük olmalı."}]}

    m_pct = _re.search(r"%\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*%", kucuk)
    pct_val = (m_pct.group(1) or m_pct.group(2)) if m_pct else None
    if pct_val is None:
        all_nums = _re.findall(r"\d+(?:[.,]\d+)?", kucuk)
        pct_val = all_nums[-1] if all_nums else None

    if ("kâr" in kucuk or "kar" in kucuk or "hedef" in kucuk) and ("yap" in kucuk or "olsun" in kucuk or "ayarla" in kucuk) and pct_val:
        yeni_tp = float(pct_val.replace(",", "."))
        return {
            "aksiyon": "AYAR_TP",
            "deger": yeni_tp,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Anlaşıldı Patron. Hisse/Fon kâr tahmin bazını **%{yeni_tp:.1f}** olarak güncelledim.",
            }],
        }

    if ("stop" in kucuk or "zarar" in kucuk) and ("yap" in kucuk or "olsun" in kucuk or "ayarla" in kucuk) and pct_val:
        yeni_sl = float(pct_val.replace(",", "."))
        return {
            "aksiyon": "AYAR_SL",
            "deger": yeni_sl,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "5. Risk & Kasa Koruma Denetçisi",
                "mesaj": f"Tamamdır Patron, Stop-Loss sınırını **-%{yeni_sl:.1f}** olarak ayarladım.",
            }],
        }

    if "otopilot" in kucuk and ("durdur" in kucuk or "kapat" in kucuk or "dur" in kucuk):
        return {
            "aksiyon": "OTOPILOT_DURDUR",
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": "Emriniz üzerine otopilotu durdurdum Patron (arka plan hisse/fon taraması sürer).",
            }],
        }

    if "otopilot" in kucuk and ("başlat" in kucuk or "baslat" in kucuk or "aç" in kucuk or "ac" in kucuk):
        return {
            "aksiyon": "OTOPILOT_BASLAT",
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Otopilotu başlattım Patron! Mevcut ana bakiyeyi baz alıp haftalık **2x (₺{haftalik_hedef:,.0f})** hedef için hisse ve fonları tarıyoruz.",
            }],
        }

    if any(w in kucuk.split() for w in ["al", "alalım", "alalim", "satın"]) and sembol:
        fiyat = float(snapshot["son_fiyat"]) if snapshot and snapshot.get("sembol") == sembol else None
        if fiyat is None:
            return {
                "aksiyon": "AL_EMRI",
                "sembol": sembol,
                "lot": istenen_lot,
                "yanitlar": [{
                    "saat": datetime.now().strftime("%H:%M:%S"),
                    "ajan_ad": "6. Baş Koordinatör",
                    "mesaj": f"Anlaşıldı Patron, **{sembol}** için canlı fiyatı ve aktif trade bakiyeni (**{nakit:,.2f} TL**) kontrol edip işlemi hazırlıyorum.",
                }],
            }
        maks_lot = int(nakit // fiyat) if fiyat > 0 else 0
        hedef_lot = istenen_lot if istenen_lot else maks_lot
        if maks_lot <= 0 or (hedef_lot * fiyat) > nakit:
            return {
                "aksiyon": "YETERSIZ_BAKIYE",
                "sembol": sembol,
                "yanitlar": [{
                    "saat": datetime.now().strftime("%H:%M:%S"),
                    "ajan_ad": "5. Risk & Kasa Koruma Denetçisi",
                    "mesaj": (
                        f"Patron, aktif trade bakiyen **{nakit:,.2f} TL** (Korunan kâr: **{korunan_kasa:,.2f} TL**). "
                        f"**{sembol}** (**{fiyat:.2f} TL**) için bu alıma bütçe yetmiyor."
                    ),
                }],
            }
        return {
            "aksiyon": "AL_EMRI",
            "sembol": sembol,
            "lot": hedef_lot,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Emredersiniz Patron! Aktif bakiyen (**{nakit:,.2f} TL**) uygun. **{sembol}** için **{hedef_lot} adet @ {fiyat:.2f} TL** alış emrini Midas'a gönderiyorum.",
            }],
        }

    if any(w in kucuk.split() for w in ["sat", "satalım", "satalim", "boz", "çık"]) and sembol:
        eldeki = pozisyonlar.get(sembol, {})
        eldeki_lot = int(float(eldeki.get("lot", 0)))
        hedef_lot = istenen_lot if istenen_lot is not None else eldeki_lot
        if hedef_lot <= 0:
            return {"aksiyon": None, "yanitlar": [{"ajan_ad": "6. Baş Koordinatör",
                    "mesaj": f"Eldeki {sembol} pozisyonu 0 görünüyor; satış için pozitif adet belirtin."}]}
        return {
            "aksiyon": "SAT_EMRI",
            "sembol": sembol,
            "lot": hedef_lot,
            "yanitlar": [{
                "saat": datetime.now().strftime("%H:%M:%S"),
                "ajan_ad": "6. Baş Koordinatör",
                "mesaj": f"Tamamdır Patron, **{sembol}** için **{hedef_lot} adet** satış emrini Midas'a iletiyorum.",
            }],
        }

    yanitlar = []
    if snapshot:
        s = snapshot["sembol"]
        f = snapshot["son_fiyat"]
        rsi = snapshot.get("rsi14", 50.0)
        destek = snapshot.get("son_20g_destek", f)
        direnc = snapshot.get("son_20g_direnc", f)
        yanitlar.append({
            "saat": datetime.now().strftime("%H:%M:%S"),
            "ajan_ad": "2. Teknik Analiz & Tahmin Uzmanı",
            "mesaj": (
                f"Patron, **{s}** şu an **₺{f}** seviyesinde. RSI({rsi}); "
                f"destek **₺{destek}**, direnç **₺{direnc}**."
            ),
        })

    poz_ozet = ", ".join(f"{k} ({v['lot']} adet @ {v['maliyet']} TL)" for k, v in pozisyonlar.items() if float(v.get("lot", 0)) > 0)
    yanitlar.append({
        "saat": datetime.now().strftime("%H:%M:%S"),
        "ajan_ad": "6. Baş Koordinatör",
        "mesaj": (
            f"Toplam Nakit: **₺{toplam_nakit:,.2f}** (*{teyit_etiket}*) | Korunan Kâr (%50): **₺{korunan_kasa:,.2f}** | "
            f"Aktif Trade: **₺{nakit:,.2f}**. Haftalık **2x** kâr hedefi (**₺{haftalik_hedef:,.0f}**) için kalan: **₺{kalan_hedef:,.2f}**."
            + (f" Eldeki hisse/fonlar: **{poz_ozet}**." if poz_ozet else " Şu an açık hisse/fon pozisyonu yok.")
            + f" Zarar sınırı **-%{sl_pct:.1f}**."
        ),
    })
    return {"aksiyon": "SOHBET", "yanitlar": yanitlar}
