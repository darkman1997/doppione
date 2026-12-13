#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
antidoppioni.py — Bot Telegram che cancella i video doppioni in un gruppo.

Regola: tiene il primo che arriva, cancella quelli uguali che arrivano dopo.
Riconosce il doppione da:
  1. file_unique_id (stesso file, anche inoltrato);
  2. dimensione + durata + risoluzione (anche senza nome file o con didascalia diversa);
  3. firma visiva della copertina/thumbnail (dHash + aHash + struttura YCbCr), durata e proporzioni:
     riconosce un video inoltrato anche quando viene ricaricato direttamente dall'utente con peso o risoluzione diversi;
  4. nome file + dimensione (anche tra video e documento).
Solo libreria standard.

Variabili d'ambiente
  TELEGRAM_TOKEN   obbligatoria  token del bot
  STATO            facoltativa   default doppioni-stato.json
  SECONDI_ASCOLTO  facoltativa   default 420 (quanto resta in ascolto prima di uscire)

Uso
  python antidoppioni.py --loop     ascolta per SECONDI_ASCOLTO secondi e processa
  python antidoppioni.py --stato    stampa il riepilogo
  python antidoppioni.py --pulisci  dimentica i doppioni in memoria (non cancella nulla)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
    TZ_ITALIA = ZoneInfo("Europe/Rome")
except Exception:
    TZ_ITALIA = timezone(timedelta(hours=1))

TELEGRAM_TOKEN = (os.environ.get("TELEGRAM_TOKEN") or "").strip()
STATO = (os.environ.get("STATO") or "doppioni-stato.json").strip()
SECONDI_ASCOLTO = int(os.environ.get("SECONDI_ASCOLTO") or 420)
TG = "https://api.telegram.org/bot{}/{}"
TG_FILE = "https://api.telegram.org/file/bot{}/{}"
TTL_GIORNI = 60  # usato solo per video_pregressi temporanei; visti e meta_visti non scadono mai
META_BUCKET_MAX = 2500
SCAMBIO_MAX_GIORNO = 1000
DESTINAZIONE_MIO_ID = -1004325315199
# Chat "Mio" note (supergroup + canale destinazione): fallback per /sbannami
# se lo stato non le elenca entrambe. Gli ID ricavati dallo stato hanno
# comunque la precedenza e vengono provati per primi.
MIO_FALLBACK_IDS = (DESTINAZIONE_MIO_ID, -1005635037143)
ARRETRATO_MAX = 900  # secondi: messaggi piu vecchi vengono ignorati (niente ondate di arretrato)
RECUPERO_MAX_GIRO = 90  # quanti video vecchi ricopiare al massimo in un giro
PAUSA_INOLTRO = 3.0  # secondi tra una copia e l'altra (Telegram: max ~20 messaggi/minuto per gruppo)
BENVENUTO_AUTO_ELIMINA_SEC = 360  # cancella il messaggio di benvenuto 6 minuti dopo l'invio
AVVISO_DEBOUNCE_SEC = 5  # aspetta qualche secondo per raggruppare raffiche di doppioni in un solo avviso
AVVISO_MAX_ATTESA_SEC = 15  # se la raffica continua, aggiorna comunque entro 15s dal primo doppione
AVVISO_AGGIORNA_MIN_SEC = 10  # intervallo minimo tra un edit e il successivo sullo stesso avviso
AVVISO_AUTO_ELIMINA_SEC = 120  # cancella l'avviso doppioni 2 minuti dopo l'ultimo aggiornamento


def tg(metodo: str, **campi) -> dict:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN mancante")
    dati = urllib.parse.urlencode({k: v for k, v in campi.items() if v is not None}).encode()
    req = urllib.request.Request(TG.format(TELEGRAM_TOKEN, metodo), data=dati)
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def carica() -> dict:
    s = {}
    if os.path.exists(STATO):
        try:
            with open(STATO, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, json.JSONDecodeError):
            s = {}
    s.setdefault("visti", {})
    s.setdefault("ultimo_update", 0)
    s.setdefault("cancellati", 0)
    s.setdefault("attivo", True)
    s.setdefault("inoltra_a", [])
    s.setdefault("in_attesa", {})
    s.setdefault("regola", {"video": 10, "minuti": 10})
    s.setdefault("chats", {})
    s.setdefault("esclusi", {})
    s.pop("testi_servizio", None)
    s.pop("pulizia", None)
    s.setdefault("cancella_servizio", True)
    s.setdefault("benvenuti_da_cancellare", [])
    s.setdefault("avvisi_doppioni", {})
    s.setdefault("coda_cancellazioni", [])
    s.setdefault("meta_visti", {})
    s.setdefault("video_pregressi", {})
    s.setdefault("bot_ruolo", {})
    s.setdefault("solo_inoltro", [])
    s.setdefault("inoltra_esclusi", [])
    s.setdefault("fonti_escluse", [])
    s.setdefault("proprietari", [])
    s.setdefault("archivio_mio", [])
    s.setdefault("scambi_inviati", {})
    s.setdefault("scambi_ricevuti", {})
    s.setdefault("scambi_attesa", {})
    s.setdefault("scambi_avviso", {})
    s.setdefault("scambi_oggi", {})
    s.setdefault("scambi_inviati_oggi", {})
    s.setdefault("scambi_notifica_mezzanotte", {})
    meta_raw = s.get("meta_visti") or {}
    if isinstance(meta_raw, dict):
        meta_norm = {}
        for mk, lst in meta_raw.items():
            if not isinstance(lst, list):
                continue
            if "|" in str(mk) and "x" in str(mk):
                parts = str(mk).split("|", 1)
                dur_s = parts[0] if parts[0].isdigit() else "0"
                wh = parts[1].split("x", 1)
                mw = int(wh[0]) if len(wh) == 2 and wh[0].isdigit() else 0
                mh = int(wh[1]) if len(wh) == 2 and wh[1].isdigit() else 0
                for voce in lst:
                    if isinstance(voce, dict):
                        v_copy = dict(voce)
                        v_copy.setdefault("dur", int(dur_s))
                        if mw > 0 and mh > 0:
                            v_copy.setdefault("w", mw)
                            v_copy.setdefault("h", mh)
                        meta_norm.setdefault(dur_s, []).append(v_copy)
            else:
                meta_norm.setdefault(str(mk), []).extend(v for v in lst if isinstance(v, dict))
        s["meta_visti"] = meta_norm
    else:
        s["meta_visti"] = {}
    if not s.get("dest_mio_configurata_v3"):
        vecchie_mio = [
            cid for cid, info in (s.get("chats") or {}).items()
            if _e_nome_destinazione((info or {}).get("titolo") or "") and str(cid) != str(DESTINAZIONE_MIO_ID)
        ]
        escl = [x for x in (s.get("inoltra_esclusi") or []) if str(x) != str(DESTINAZIONE_MIO_ID)]
        escl_set = {str(e) for e in escl}
        for vid in [str(x) for x in (s.get("inoltra_a") or []) if str(x) != str(DESTINAZIONE_MIO_ID)] + [str(c) for c in vecchie_mio]:
            if vid not in escl_set:
                escl.append(vid)
                escl_set.add(vid)
        s["inoltra_esclusi"] = escl
        for vcid in vecchie_mio:
            (s.get("chats") or {}).pop(vcid, None)
            (s.get("bot_ruolo") or {}).pop(vcid, None)
            (s.get("admin") or {}).pop(vcid, None)
        s["inoltra_a"] = [DESTINAZIONE_MIO_ID]
        s.setdefault("chats", {})[str(DESTINAZIONE_MIO_ID)] = {"titolo": "Mio", "tipo": "supergroup"}
        visti_coda = set()
        coda_pulita = []
        for voce in (s.get("coda_inoltro") or []):
            orig = voce.get("f")
            mid = voce.get("m")
            if not orig or not mid or str(orig) == str(DESTINAZIONE_MIO_ID):
                continue
            key = (str(orig), mid)
            if key not in visti_coda:
                visti_coda.add(key)
                coda_pulita.append({"d": DESTINAZIONE_MIO_ID, "f": orig, "m": mid})
        s["coda_inoltro"] = coda_pulita
        s["dest_mio_configurata"] = True
        s["dest_mio_configurata_v2"] = True
        s["dest_mio_configurata_v3"] = True
    _sincronizza_destinazione_mio(s)
    escl_fonti = {str(x) for x in (s.get("fonti_escluse") or [])}
    if escl_fonti:
        for fcid in list(escl_fonti):
            if not _e_destinazione_inoltro(fcid, s):
                (s.get("chats") or {}).pop(fcid, None)
                (s.get("bot_ruolo") or {}).pop(fcid, None)
                (s.get("admin") or {}).pop(fcid, None)
        s["coda_inoltro"] = [
            v for v in (s.get("coda_inoltro") or [])
            if str(v.get("f")) not in escl_fonti or _e_destinazione_inoltro(v.get("f"), s)
        ]
    _importa_copia_video_stato(s)
    _backfill_meta_da_visti(s)
    s["archivio_mio"] = [
        v for v in (s.get("archivio_mio") or [])
        if isinstance(v, dict) and _e_destinazione_inoltro(v.get("c"), s)
    ]
    _bootstrap_archivio_mio(s)
    return s


def _backfill_meta_da_visti(s: dict) -> int:
    """Rende usabili anche le vecchie chiavi di 'visti' (d:/s:) per il confronto con tolleranza di meta_visti."""
    visti = s.get("visti") or {}
    if not visti:
        return 0
    meta = s.setdefault("meta_visti", {})
    esistenti_d: set[tuple[int, int, int, int]] = set()
    esistenti_sd: set[tuple[int, int]] = set()
    for dur_k, lst in meta.items():
        if not isinstance(lst, list):
            continue
        for voce in lst:
            if not isinstance(voce, dict):
                continue
            b = int(voce.get("b") or 0)
            dur = int(voce.get("dur") or (int(dur_k) if str(dur_k).isdigit() else 0))
            w = int(voce.get("w") or 0)
            h = int(voce.get("h") or 0)
            if b > 0 and dur > 0:
                esistenti_d.add((b, dur, w, h))
                esistenti_sd.add((b, dur))
    aggiunti = 0
    oggi = date.today().isoformat()
    chiavi_d = [(k, info) for k, info in visti.items() if str(k).startswith("d:")]
    chiavi_s = [(k, info) for k, info in visti.items() if str(k).startswith("s:")]
    for k, info in chiavi_d:
        parti = str(k)[2:].split("|")
        if len(parti) != 3 or "x" not in parti[2]:
            continue
        b_s, dur_s, wh_s = parti
        w_s, h_s = wh_s.split("x", 1)
        if not (b_s.isdigit() and dur_s.isdigit() and w_s.isdigit() and h_s.isdigit()):
            continue
        b, dur, w, h = int(b_s), int(dur_s), int(w_s), int(h_s)
        if b <= 0 or dur <= 0 or (b, dur, w, h) in esistenti_d:
            continue
        esistenti_d.add((b, dur, w, h))
        esistenti_sd.add((b, dur))
        d_val = (info or {}).get("d") if isinstance(info, dict) else None
        meta.setdefault(str(dur), []).append({
            "d": d_val or oggi,
            "dur": dur,
            "w": w,
            "h": h,
            "ar": round(w / float(h), 4) if w > 0 and h > 0 else 0.0,
            "b": b,
            "t": 0,
        })
        aggiunti += 1
    for k, info in chiavi_s:
        parti = str(k)[2:].split("|")
        if len(parti) != 2:
            continue
        b_s, dur_s = parti
        if not (b_s.isdigit() and dur_s.isdigit()):
            continue
        b, dur = int(b_s), int(dur_s)
        if b <= 0 or dur <= 0 or (b, dur) in esistenti_sd:
            continue
        esistenti_sd.add((b, dur))
        d_val = (info or {}).get("d") if isinstance(info, dict) else None
        meta.setdefault(str(dur), []).append({
            "d": d_val or oggi,
            "dur": dur,
            "w": 0,
            "h": 0,
            "ar": 0.0,
            "b": b,
            "t": 0,
        })
        aggiunti += 1
    return aggiunti


def _importa_copia_video_stato(s: dict) -> int:
    """Se esiste copia_video_stato.json nella stessa cartella, importa le sue chiavi size|durata in visti."""
    base_dir = os.path.dirname(os.path.abspath(STATO)) or "."
    candidati = [
        os.path.join(base_dir, "copia_video_stato.json"),
        "copia_video_stato.json",
    ]
    percorso = next((p for p in candidati if os.path.exists(p)), None)
    if not percorso:
        return 0
    try:
        with open(percorso, encoding="utf-8") as f:
            dati = json.load(f)
    except (OSError, json.JSONDecodeError):
        return 0
    copiati = (dati or {}).get("copiati") or {}
    if not isinstance(copiati, dict):
        return 0
    visti = s.setdefault("visti", {})
    oggi = date.today().isoformat()
    nuovi = 0
    for lista in copiati.values():
        if not isinstance(lista, list):
            continue
        for item in lista:
            if isinstance(item, str) and item.startswith("sd:"):
                k_norm = "s:" + item[3:]
                if k_norm not in visti:
                    visti[k_norm] = {"d": oggi, "src": "copia_video"}
                    nuovi += 1
    if nuovi:
        print("importati {} video gia inviati da copia_video_stato.json".format(nuovi))
    return nuovi


SALVA_OGNI_SEC = 20.0  # durante il ciclo lo stato su disco si aggiorna al massimo ogni ~20 s
PULIZIA_OGNI_SEC = 3600.0  # le scansioni di pulizia complete non servono a ogni salvataggio
_ULTIMO_SALVATAGGIO = 0.0
_ULTIMA_PULIZIA_STATO = 0.0


def salva(s: dict, forza: bool = False) -> bool:
    """Scrive lo stato su disco, ma non a ogni giro: lo stato vero vive in memoria.

    Con forza=True (uscita, --pulisci) scrive sempre. Ritorna True se ha scritto.
    """
    global _ULTIMO_SALVATAGGIO, _ULTIMA_PULIZIA_STATO
    adesso = time.time()
    if not forza and adesso - _ULTIMO_SALVATAGGIO < SALVA_OGNI_SEC:
        return False
    if forza or adesso - _ULTIMA_PULIZIA_STATO >= PULIZIA_OGNI_SEC:
        _pulisci_stato(s)
        _ULTIMA_PULIZIA_STATO = adesso
    with open(STATO, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, separators=(",", ":"))
    _ULTIMO_SALVATAGGIO = adesso
    return True


def _pulisci_stato(s: dict) -> None:
    limite_preg = date.today().toordinal() - TTL_GIORNI
    oggi = date.today().isoformat()
    visti = s.get("visti") or {}
    for k, v in list(visti.items()):
        if not isinstance(v, dict):
            visti[k] = {"d": oggi}
        elif not v.get("d"):
            v["d"] = oggi
    meta = s.get("meta_visti") or {}
    for mk in list(meta):
        validi = [voce for voce in (meta[mk] or []) if isinstance(voce, dict)]
        if validi:
            meta[mk] = validi[-META_BUCKET_MAX:]
        else:
            meta.pop(mk, None)
    pregressi = s.get("video_pregressi") or {}
    for pk in list(pregressi):
        try:
            if date.fromisoformat(pregressi[pk]["il"]).toordinal() < limite_preg:
                pregressi.pop(pk, None)
        except (KeyError, TypeError, ValueError):
            pregressi.pop(pk, None)
    oggi_it = _oggi_italia()
    for campo_giorno in ("scambi_oggi", "scambi_inviati_oggi"):
        mappa_g = s.get(campo_giorno)
        if isinstance(mappa_g, dict):
            for uk in list(mappa_g):
                if not isinstance(mappa_g[uk], dict) or mappa_g[uk].get("d") != oggi_it:
                    mappa_g.pop(uk, None)


# --------------------------------------------------------------------------
# video e riconoscimento visivo (inoltri vs caricamenti diretti)
# --------------------------------------------------------------------------

NOMI_GENERICI = {
    "video", "videoclip", "movie", "clip", "document", "media", "file",
    "img", "vid", "mov", "mp4", "screenrecording", "telegram", "download",
    "whatsappvideo", "trimmed", "export", "output",
}


def _origine_inoltro(msg: dict) -> str:
    fo = msg.get("forward_origin") or {}
    if isinstance(fo, dict) and fo.get("type") == "channel":
        cid = (fo.get("chat") or {}).get("id")
        mid = fo.get("message_id")
        if cid and mid:
            return "{}|{}".format(cid, mid)
    fc = msg.get("forward_from_chat") or {}
    fmid = msg.get("forward_from_message_id")
    if fc.get("id") and fmid:
        return "{}|{}".format(fc["id"], fmid)
    return ""


def _stem_specifico(nome: str) -> str:
    if not nome:
        return ""
    base = nome.rsplit(".", 1)[0].lower()
    pulito = "".join(ch for ch in base if ch.isalnum())
    if len(pulito) < 10 or pulito in NOMI_GENERICI or pulito.isdigit():
        return ""
    return pulito


def video_del_messaggio(msg: dict) -> dict | None:
    """Restituisce i dati del video contenuto nel messaggio, se c'è."""
    fwd = _origine_inoltro(msg)
    for campo in ("video", "animation", "video_note"):
        if msg.get(campo):
            v = msg[campo]
            th = v.get("thumbnail") or v.get("thumb") or {}
            return {
                "unico": v.get("file_unique_id") or "",
                "nome": v.get("file_name") or "",
                "dim": int(v.get("file_size") or v.get("file_size_bytes") or 0),
                "durata": int(v.get("duration") or 0),
                "w": int(v.get("width") or 0),
                "h": int(v.get("height") or 0),
                "thumb_id": th.get("file_id") or "",
                "thumb_unico": th.get("file_unique_id") or "",
                "thumb_dim": int(th.get("file_size") or 0),
                "thumb_w": int(th.get("width") or 0),
                "thumb_h": int(th.get("height") or 0),
                "fwd": fwd,
            }
    doc = msg.get("document") or {}
    mime = (doc.get("mime_type") or "").lower()
    if doc and (mime.startswith("video/") or (doc.get("file_name") or "").lower().endswith(
            (".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v"))):
        th = doc.get("thumbnail") or doc.get("thumb") or {}
        return {
            "unico": doc.get("file_unique_id") or "",
            "nome": doc.get("file_name") or "",
            "dim": int(doc.get("file_size") or 0),
            "durata": 0,
            "w": 0,
            "h": 0,
            "thumb_id": th.get("file_id") or "",
            "thumb_unico": th.get("file_unique_id") or "",
            "thumb_dim": int(th.get("file_size") or 0),
            "thumb_w": int(th.get("width") or 0),
            "thumb_h": int(th.get("height") or 0),
            "fwd": fwd,
        }
    return None


def chiavi(v: dict) -> list[str]:
    """Chiavi esatte con cui riconoscere lo stesso video anche senza nome file o didascalia."""
    k = []
    if v.get("unico"):
        k.append("u:" + v["unico"])
    if v.get("thumb_unico"):
        k.append("t:" + v["thumb_unico"])
    if v.get("fwd"):
        k.append("fwd:" + v["fwd"])
    dim = int(v.get("dim") or 0)
    durata = int(v.get("durata") or 0)
    w = int(v.get("w") or 0)
    h = int(v.get("h") or 0)
    if dim > 0 and durata > 0 and w > 0 and h > 0:
        k.append("d:{}|{}|{}x{}".format(dim, durata, w, h))
    if dim > 0 and durata > 0:
        k.append("s:{}|{}".format(dim, durata))
    nome = "".join(ch for ch in (v.get("nome") or "").lower() if ch.isalnum())
    if nome and dim > 0:
        k.append("f:{}|{}".format(nome, dim))
        if durata > 0:
            k.append("n:{}|{}|{}".format(nome, dim, durata))
    return k


def _resample_bilinear(grid: list[float], bw: int, bh: int, tw: int, th: int) -> list[float]:
    out = []
    for y in range(th):
        fy = (y + 0.5) * bh / th - 0.5
        y0 = max(0, min(bh - 1, int(math.floor(fy))))
        y1 = max(0, min(bh - 1, y0 + 1))
        wy = max(0.0, min(1.0, fy - y0))
        for x in range(tw):
            fx = (x + 0.5) * bw / tw - 0.5
            x0 = max(0, min(bw - 1, int(math.floor(fx))))
            x1 = max(0, min(bw - 1, x0 + 1))
            wx = max(0.0, min(1.0, fx - x0))
            val = (
                (grid[y0 * bw + x0] * (1.0 - wx) + grid[y0 * bw + x1] * wx) * (1.0 - wy)
                + (grid[y1 * bw + x0] * (1.0 - wx) + grid[y1 * bw + x1] * wx) * wy
            )
            out.append(val)
    return out


def _decodifica_jpeg_dc_yuv(data: bytes):
    """Decodifica i blocchi DC (Y, Cb, Cr) di una thumbnail JPEG baseline o progressiva in puro Python."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    pos, n = 2, len(data)
    huff, comps, comp_map, q_tables, dri, w, h = {}, [], {}, {}, 0, 0, 0
    is_prog = False
    grids = {}
    scan_count = 0

    while pos + 2 <= n:
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0x00, 0xD8, 0xD9) or (0xD0 <= marker <= 0xD7):
            if marker == 0xD9:
                break
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        seg, pos = data[pos + 2:pos + seg_len], pos + seg_len
        if marker in (0xC0, 0xC1, 0xC2):
            if len(seg) < 6:
                return None
            is_prog = marker == 0xC2
            h, w, nc = struct.unpack(">HHB", seg[1:6])
            comps, comp_map, off = [], {}, 6
            for i in range(nc):
                if off + 3 > len(seg):
                    return None
                cid, samp, qt = seg[off:off + 3]
                off += 3
                info = {"id": cid, "h": max(1, samp >> 4), "v": max(1, samp & 0x0F), "qt": qt, "idx": i}
                comps.append(info)
                comp_map[cid] = info
            if w <= 0 or h <= 0 or not comps:
                return None
            max_h = max(c["h"] for c in comps)
            max_v = max(c["v"] for c in comps)
            mcu_cols = (w + 8 * max_h - 1) // (8 * max_h)
            mcu_rows = (h + 8 * max_v - 1) // (8 * max_v)
            if mcu_cols <= 0 or mcu_rows <= 0 or mcu_cols * mcu_rows > 10000:
                return None
            grids = {}
            for c in comps[:3]:
                bw, bh = mcu_cols * c["h"], mcu_rows * c["v"]
                grids[c["idx"]] = (bw, bh, [128.0] * (bw * bh))
        elif marker == 0xDB:
            off = 0
            while off < len(seg):
                pq, tq = seg[off] >> 4, seg[off] & 0x0F
                off += 1
                if off + (64 if pq == 0 else 128) > len(seg):
                    break
                q_tables[tq] = seg[off] if pq == 0 else struct.unpack(">H", seg[off:off + 2])[0]
                off += 64 if pq == 0 else 128
        elif marker == 0xDD and len(seg) >= 2:
            dri = struct.unpack(">H", seg[:2])[0]
        elif marker == 0xC4:
            off = 0
            while off + 17 <= len(seg):
                tc, th = seg[off] >> 4, seg[off] & 0x0F
                off += 1
                counts = list(seg[off:off + 16])
                off += 16
                table, code = {}, 0
                for bits_len, cnt in enumerate(counts, 1):
                    for _ in range(cnt):
                        if off >= len(seg):
                            return None
                        table[(bits_len, code)] = seg[off]
                        off += 1
                        code += 1
                    code <<= 1
                huff[(tc, th)] = table
        elif marker == 0xDA:
            if not comps or not grids or len(seg) < 1:
                return None
            ns, off = seg[0], 1
            scan_comps = []
            for _ in range(ns):
                if off + 2 > len(seg):
                    return None
                cid, td_ta = seg[off], seg[off + 1]
                off += 2
                if cid not in comp_map:
                    return None
                scan_comps.append((comp_map[cid], td_ta >> 4, td_ta & 0x0F))
            if not scan_comps or off + 3 > len(seg):
                return None
            ss, se, ah_al = seg[off], seg[off + 1], seg[off + 2]
            ah, al = ah_al >> 4, ah_al & 0x0F
            if is_prog and (ss != 0 or ah != 0):
                break

            max_h = max(c["h"] for c in comps)
            max_v = max(c["v"] for c in comps)
            mcu_cols = (w + 8 * max_h - 1) // (8 * max_h)
            mcu_rows = (h + 8 * max_v - 1) // (8 * max_v)
            bit_buf = bit_cnt = 0
            idx = pos

            def next_bit() -> int:
                nonlocal bit_buf, bit_cnt, idx
                while bit_cnt == 0:
                    if idx >= n:
                        raise EOFError
                    b = data[idx]
                    idx += 1
                    if b == 0xFF:
                        if idx >= n:
                            raise EOFError
                        b2 = data[idx]
                        if b2 == 0x00:
                            idx += 1
                        elif 0xD0 <= b2 <= 0xD7:
                            idx += 1
                            continue
                        else:
                            idx -= 1
                            raise EOFError
                    bit_buf = (bit_buf << 8) | b
                    bit_cnt = 8
                bit_cnt -= 1
                return (bit_buf >> bit_cnt) & 1

            def read_bits(k: int) -> int:
                v = 0
                for _ in range(k):
                    v = (v << 1) | next_bit()
                return v

            def read_huff(tbl: dict) -> int:
                code = 0
                for length in range(1, 17):
                    code = (code << 1) | next_bit()
                    sym = tbl.get((length, code))
                    if sym is not None:
                        return sym
                raise ValueError("huff")

            preds = {c["id"]: 0 for c in comps}
            mcu_idx = 0
            try:
                if is_prog and ns == 1:
                    comp, td, _ta = scan_comps[0]
                    dc_tbl = huff[(0, td)]
                    q0 = q_tables.get(comp["qt"], 1)
                    w_comp = (w * comp["h"] + max_h - 1) // max_h
                    h_comp = (h * comp["v"] + max_v - 1) // max_v
                    cols = (w_comp + 7) // 8
                    rows = (h_comp + 7) // 8
                    for by in range(rows):
                        for bx in range(cols):
                            if dri and mcu_idx > 0 and mcu_idx % dri == 0:
                                bit_buf = bit_cnt = 0
                                if idx + 1 < n and data[idx] == 0xFF and 0xD0 <= data[idx + 1] <= 0xD7:
                                    idx += 2
                                preds[comp["id"]] = 0
                            s_dc = read_huff(dc_tbl)
                            if s_dc:
                                val_b = read_bits(s_dc)
                                if val_b < (1 << (s_dc - 1)):
                                    val_b -= (1 << s_dc) - 1
                                preds[comp["id"]] += val_b
                            cidx = comp["idx"]
                            if cidx in grids:
                                bw, bh, g = grids[cidx]
                                if by < bh and bx < bw:
                                    g[by * bw + bx] = max(0.0, min(255.0, (preds[comp["id"]] << al) * q0 / 8.0 + 128.0))
                            mcu_idx += 1
                else:
                    for mr in range(mcu_rows):
                        for mc in range(mcu_cols):
                            if dri and mcu_idx > 0 and mcu_idx % dri == 0:
                                bit_buf = bit_cnt = 0
                                if idx + 1 < n and data[idx] == 0xFF and 0xD0 <= data[idx + 1] <= 0xD7:
                                    idx += 2
                                for cid in preds:
                                    preds[cid] = 0
                            for comp, td, ta in scan_comps:
                                dc_tbl = huff[(0, td)]
                                ac_tbl = huff.get((1, ta)) if not is_prog else None
                                q0 = q_tables.get(comp["qt"], 1)
                                for vr in range(comp["v"]):
                                    for hr in range(comp["h"]):
                                        s_dc = read_huff(dc_tbl)
                                        if s_dc:
                                            val_b = read_bits(s_dc)
                                            if val_b < (1 << (s_dc - 1)):
                                                val_b -= (1 << s_dc) - 1
                                            preds[comp["id"]] += val_b
                                        cidx = comp["idx"]
                                        if cidx in grids:
                                            bw, _, g = grids[cidx]
                                            bx = mc * comp["h"] + hr
                                            by = mr * comp["v"] + vr
                                            dc_val = (preds[comp["id"]] << al) if is_prog else preds[comp["id"]]
                                            g[by * bw + bx] = max(0.0, min(255.0, dc_val * q0 / 8.0 + 128.0))
                                        if not is_prog and se > 0 and ac_tbl is not None:
                                            k = 1
                                            while k < 64:
                                                sym = read_huff(ac_tbl)
                                                if sym == 0:
                                                    break
                                                if sym == 0xF0:
                                                    k += 16
                                                else:
                                                    if sym & 0x0F:
                                                        read_bits(sym & 0x0F)
                                                    k += (sym >> 4) + 1
                            mcu_idx += 1
            except (EOFError, ValueError, KeyError):
                pass
            scan_count += 1
            pos = idx
            if not is_prog or (ns > 1) or scan_count >= min(3, len(comps)):
                break
    if 0 not in grids:
        return None
    return grids[0], grids.get(1), grids.get(2)


def _firma_da_bytes(img_bytes: bytes) -> dict | None:
    dec = _decodifica_jpeg_dc_yuv(img_bytes)
    if dec is None:
        ff = shutil.which("ffmpeg")
        if ff:
            try:
                raw = subprocess.check_output(
                    [ff, "-loglevel", "error", "-i", "pipe:0", "-sws_flags", "area",
                     "-vf", "scale=16:16,format=yuvj444p", "-f", "rawvideo", "pipe:1"],
                    input=img_bytes,
                    timeout=4,
                )
                if len(raw) == 768:
                    dec = (
                        (16, 16, [float(b) for b in raw[:256]]),
                        (16, 16, [float(b) for b in raw[256:512]]),
                        (16, 16, [float(b) for b in raw[512:768]]),
                    )
            except Exception:
                dec = None
    if dec is None:
        return None
    (yw, yh, yg), u_info, v_info = dec
    g98 = _resample_bilinear(yg, yw, yh, 9, 8)
    dh = 0
    for y in range(8):
        for x in range(8):
            dh = (dh << 1) | (1 if g98[y * 9 + x] > g98[y * 9 + x + 1] else 0)
    g88 = _resample_bilinear(yg, yw, yh, 8, 8)
    mu = sum(g88) / 64.0
    var = math.sqrt(sum((val - mu) ** 2 for val in g88) / 64.0)
    ah = 0
    for val in g88:
        ah = (ah << 1) | (1 if val >= mu else 0)
    denom = max(1.0, 2.0 * var)
    vec = "".join(
        format(max(0, min(15, int(round(((val - mu) / denom + 1.0) * 7.5)))), "x")
        for val in g88
    )
    cvec = ""
    if u_info and v_info:
        uw, uh, ug = u_info
        vw, vh, vg = v_info
        u4 = _resample_bilinear(ug, uw, uh, 4, 4)
        v4 = _resample_bilinear(vg, vw, vh, 4, 4)
        cvec = "".join(
            format(max(0, min(15, int(round((val - 64.0) / 128.0 * 15.0)))), "x")
            for val in (u4 + v4)
        )
    return {
        "dh": format(dh, "016x"),
        "ah": format(ah, "016x"),
        "vec": vec,
        "cvec": cvec,
        "var": int(round(var)),
    }


def firma_thumbnail(v: dict) -> dict | None:
    """Scarica la piccola thumbnail (pochi KB) e ne calcola la firma visiva percettiva."""
    thumb_id = (v.get("thumb_id") or "").strip()
    if not thumb_id or not TELEGRAM_TOKEN:
        return None
    for tentativo in (1, 2):
        try:
            info = tg("getFile", file_id=thumb_id)
            fpath = ((info.get("result") or {}).get("file_path") or "").strip()
            if not fpath:
                return None
            url = TG_FILE.format(TELEGRAM_TOKEN, urllib.parse.quote(fpath, safe="/"))
            with urllib.request.urlopen(url, timeout=12) as resp:
                raw = resp.read(512 * 1024)
            if not raw:
                return None
            return _firma_da_bytes(raw)
        except Exception:
            if tentativo == 1:
                time.sleep(0.3)
    return None


def _aspect_ratio(v: dict) -> float:
    w = int(v.get("w") or 0)
    h = int(v.get("h") or 0)
    if w > 0 and h > 0:
        return w / float(h)
    tw = int(v.get("thumb_w") or 0)
    th = int(v.get("thumb_h") or 0)
    if tw > 0 and th > 0 and not (tw == 320 and th == 320):
        return tw / float(th)
    return 0.0


def _ar_compatibili(ar1: float, ar2: float) -> bool:
    if ar1 <= 0 or ar2 <= 0:
        return True
    return abs(ar1 - ar2) / max(ar1, ar2) <= 0.12


def _confronta_firme(f1: dict, f2: dict) -> tuple[float, float, int, int, float] | None:
    if not f1 or not f2 or not f1.get("vec") or not f2.get("vec"):
        return None
    va = [int(ch, 16) - 7.5 for ch in f1["vec"]]
    vb = [int(ch, 16) - 7.5 for ch in f2["vec"]]
    na = math.sqrt(sum(x * x for x in va)) or 1.0
    nb = math.sqrt(sum(x * x for x in vb)) or 1.0
    cos_y = sum(x * y for x, y in zip(va, vb)) / (na * nb)
    mad_y = sum(abs(x - y) for x, y in zip(va, vb)) / 64.0
    ah_dist = (int(f1["ah"], 16) ^ int(f2["ah"], 16)).bit_count() if f1.get("ah") and f2.get("ah") else 64
    dh_dist = (int(f1["dh"], 16) ^ int(f2["dh"], 16)).bit_count() if f1.get("dh") and f2.get("dh") else 64
    col_mad = 0.0
    if f1.get("cvec") and f2.get("cvec"):
        col_mad = sum(abs(int(x, 16) - int(y, 16)) for x, y in zip(f1["cvec"], f2["cvec"])) / 32.0
    return cos_y, mad_y, ah_dist, dh_dist, col_mad


def _doppione_forte_senza_firma(v: dict, s: dict) -> str | None:
    """Regola forte che non richiede la thumbnail: stessa durata e risoluzione,
    dimensione quasi identica (la stessa soglia della regola 3 di trova_quasi_doppione,
    che la firma visiva non puo smentire oltre i 1024 byte gia accettati li).

    Non usa il nome file: un nome uguale puo essere smentito dalla firma
    (chiaramente_diversi), quindi quel controllo resta dopo il download.
    """
    durata = int(v.get("durata") or 0)
    dim = int(v.get("dim") or 0)
    w = int(v.get("w") or 0)
    h = int(v.get("h") or 0)
    if durata < 5 or dim <= 0 or w <= 0 or h <= 0:
        return None
    for prec in (s.get("meta_visti") or {}).get(str(durata)) or []:
        if int(prec.get("dur") or 0) != durata:
            continue
        if int(prec.get("w") or 0) != w or int(prec.get("h") or 0) != h:
            continue
        b_prec = int(prec.get("b") or 0)
        if b_prec > 0 and abs(dim - b_prec) <= 1024:
            return "quasi:size:{}".format(durata)
    return None


def trova_quasi_doppione(v: dict, s: dict, firma: dict | None = None) -> str | None:
    """Rileva copie inoltrate vs caricate direttamente (anche con peso/risoluzione/durata diversi)."""
    durata = int(v.get("durata") or 0)
    dim = int(v.get("dim") or 0)
    w = int(v.get("w") or 0)
    h = int(v.get("h") or 0)
    ar = _aspect_ratio(v)
    td = int(v.get("thumb_dim") or 0)
    stem = _stem_specifico(v.get("nome") or "")
    meta = s.get("meta_visti") or {}
    if not meta:
        return None

    candidati = []
    if durata > 0:
        tol = max(3, min(6, int(durata * 0.06)))
        chiavi_dur = [str(d) for d in range(max(1, durata - tol), durata + tol + 1)]
        chiavi_dur.append("0")
        for ck in chiavi_dur:
            for prec in meta.get(ck) or []:
                candidati.append(prec)
    else:
        for lst in meta.values():
            for prec in lst or []:
                candidati.append(prec)

    for prec in candidati:
        d_prec = int(prec.get("dur") or 0)
        w_prec = int(prec.get("w") or 0)
        h_prec = int(prec.get("h") or 0)
        ar_prec = float(prec.get("ar") or (w_prec / float(h_prec) if w_prec > 0 and h_prec > 0 else 0.0))
        if w_prec == 320 and h_prec == 320 and d_prec == 0:
            ar_prec = 0.0
        ar_ok = _ar_compatibili(ar, ar_prec)

        b_prec = int(prec.get("b") or 0)
        confronto = _confronta_firme(firma, prec) if (firma and prec.get("vec")) else None
        chiaramente_diversi = bool(confronto and confronto[0] < 0.45 and confronto[1] > 2.5)

        # Regola 1: corrispondenza visiva della thumbnail (inoltrato vs caricato, tagliato o con barre nere)
        if confronto is not None:
            cos_y, mad_y, ah_dist, _dh_dist, col_mad = confronto
            v1 = int(firma.get("var") or 0)
            v2 = int(prec.get("var") or 0)
            if v1 >= 9 and v2 >= 9:
                if ar_ok:
                    if durata > 0 and d_prec > 0:
                        diff_dur = abs(durata - d_prec)
                        if diff_dur <= 1 and (
                            (cos_y >= 0.80 and mad_y <= 1.75 and ah_dist <= 15 and col_mad <= 2.3)
                            or (cos_y >= 0.88 and mad_y <= 1.35 and col_mad <= 2.6)
                        ):
                            return "quasi:visivo:{}s/{}s".format(durata, d_prec)
                        if diff_dur > 1 and cos_y >= 0.85 and mad_y <= 1.40 and ah_dist <= 10 and col_mad <= 1.5:
                            return "quasi:visivo:{}s/{}s".format(durata, d_prec)
                    elif cos_y >= 0.86 and mad_y <= 1.15 and ah_dist <= 10 and col_mad <= 1.5:
                        return "quasi:visivo-doc"
                elif (durata == 0 or d_prec == 0 or abs(durata - d_prec) <= 4) and (
                    cos_y >= 0.86 and mad_y <= 1.25 and ah_dist <= 10 and col_mad <= 1.5
                ):
                    return "quasi:visivo-crop:{}s/{}s".format(durata, d_prec)

        if not ar_ok:
            continue

        if chiaramente_diversi:
            if dim > 0 and b_prec > 0 and durata >= 5 and d_prec == durata and w > 0 and w == w_prec and h == h_prec:
                if abs(dim - b_prec) <= 1024:
                    return "quasi:size:{}".format(durata)
            continue

        # Regola 2: nome file specifico identico + durata/proporzioni compatibili
        stem_prec = prec.get("stem") or ""
        if stem and stem_prec and stem == stem_prec:
            if durata == 0 or d_prec == 0 or abs(durata - d_prec) <= 2:
                return "quasi:nome:{}".format(durata or d_prec)

        # Regola 3: stessa risoluzione e stessa durata con peso o thumbnail quasi identici
        if durata >= 5 and d_prec == durata and dim > 0 and b_prec > 0 and w > 0 and w == w_prec and h == h_prec:
            diff_b = abs(dim - b_prec)
            max_b = max(dim, b_prec)
            if diff_b <= max(16384, int(max_b * 0.015)):
                return "quasi:size:{}|{}x{}".format(durata, w, h)
            t_prec = int(prec.get("t") or 0)
            if durata >= 10 and td > 0 and t_prec > 0 and diff_b <= int(max_b * 0.35):
                if abs(td - t_prec) <= max(150, int(max(td, t_prec) * 0.015)):
                    return "quasi:thumb:{}|{}x{}".format(durata, w, h)
    return None


def registra_meta_video(v: dict, s: dict, firma: dict | None = None) -> None:
    durata = int(v.get("durata") or 0)
    dim = int(v.get("dim") or 0)
    if dim <= 0 and not firma:
        return
    meta = s.setdefault("meta_visti", {})
    chiave_dur = str(durata)
    lista = meta.setdefault(chiave_dur, [])
    voce = {
        "d": date.today().isoformat(),
        "dur": durata,
        "w": int(v.get("w") or 0),
        "h": int(v.get("h") or 0),
        "ar": round(_aspect_ratio(v), 4),
        "b": dim,
        "t": int(v.get("thumb_dim") or 0),
    }
    stem = _stem_specifico(v.get("nome") or "")
    if stem:
        voce["stem"] = stem
    if firma:
        voce["dh"] = firma["dh"]
        voce["ah"] = firma["ah"]
        voce["vec"] = firma["vec"]
        if firma.get("cvec"):
            voce["cvec"] = firma["cvec"]
        voce["var"] = firma["var"]
    lista.append(voce)
    if len(lista) > META_BUCKET_MAX:
        del lista[:len(lista) - META_BUCKET_MAX]


def e_arretrato(msg: dict) -> bool:
    """True se il messaggio e piu vecchio della soglia: non va toccato."""
    return time.time() - float(msg.get("date") or 0) > ARRETRATO_MAX


_CANCELLA_RIPRESA = 0.0
_AVVISO_RIPRESA = 0.0
CANCELLA_MAX_LOTE = 25


def _accoda_cancellazione(chat_id, mid: int, s: dict) -> None:
    if not chat_id or not mid:
        return
    coda = s.setdefault("coda_cancellazioni", [])
    if any(str(v.get("c")) == str(chat_id) and int(v.get("m") or 0) == int(mid) for v in coda):
        return
    coda.append({"c": chat_id, "m": int(mid)})
    if len(coda) > 2000:
        del coda[:len(coda) - 2000]


def _elimina_o_accoda(chat_id, mid: int | None, s: dict) -> bool:
    """Prova a cancellare subito; se Telegram frena (429/rete), accoda senza bloccare."""
    global _CANCELLA_RIPRESA
    if not chat_id or not mid:
        return False
    if time.time() < _CANCELLA_RIPRESA:
        _accoda_cancellazione(chat_id, int(mid), s)
        return True
    try:
        tg("deleteMessage", chat_id=chat_id, message_id=int(mid))
        return True
    except urllib.error.HTTPError as e:
        corpo = {}
        try:
            corpo = json.loads(e.read() or b"{}")
        except Exception:
            pass
        if e.code == 429:
            attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
            _CANCELLA_RIPRESA = time.time() + max(2, min(attesa, 60))
            _accoda_cancellazione(chat_id, int(mid), s)
            print("troppe cancellazioni, accodo msg {} (pausa {} s)".format(mid, attesa))
            return True
        print("non riesco a cancellare: {} {}".format(e.code, corpo.get("description", "")))
        return False
    except (urllib.error.URLError, OSError) as e:
        _accoda_cancellazione(chat_id, int(mid), s)
        print("rete ballerina mentre cancellavo (accodato {}): {}".format(mid, e))
        return True


def processa_cancellazioni(s: dict) -> None:
    """Svuota a blocchi eventuali cancellazioni rimandate da un 429."""
    global _CANCELLA_RIPRESA
    if time.time() < _CANCELLA_RIPRESA:
        return
    coda = s.get("coda_cancellazioni") or []
    if not coda:
        return
    fatti = 0
    while coda and fatti < CANCELLA_MAX_LOTE:
        voce = coda[0]
        try:
            tg("deleteMessage", chat_id=voce["c"], message_id=int(voce["m"]))
            coda.pop(0)
            fatti += 1
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            if e.code == 429:
                attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
                _CANCELLA_RIPRESA = time.time() + max(2, min(attesa, 60))
                print("cancellazioni in coda: pausa {} s (restano {})".format(attesa, len(coda)))
                return
            coda.pop(0)
        except (urllib.error.URLError, OSError) as e:
            print("rete ballerina in processa_cancellazioni: {}".format(e))
            return


def _testo_avviso_doppione(voce: dict, s: dict) -> str:
    chi = str(voce.get("chi") or "")
    dati = (s.get("in_attesa") or {}).get(chi) or {}
    obiettivo = int((s.get("regola") or {}).get("video", 10))
    mancano = max(1, obiettivo - int(dati.get("video", 0)))
    scartati = max(1, int(voce.get("scartati", 1)))
    chi_tag = menzione(voce.get("u") or {"id": chi})
    coda_mancano = (
        "devi mandare ancora 1 video."
        if mancano == 1
        else "te ne mancano ancora {}.".format(mancano)
    )
    if scartati == 1:
        return "{} il video era doppione e l'ho eliminato (non riavvia il timer): {}".format(chi_tag, coda_mancano)
    return "{} ho eliminato {} video doppioni (non riavviano il timer): {}".format(chi_tag, scartati, coda_mancano)


def _invia_avviso_non_bloccante(testo: str, chat_id) -> tuple[int | None, int]:
    """Invia senza bloccare il ciclo; se Telegram frena (429), restituisce retry_after."""
    try:
        ris = tg("sendMessage", chat_id=chat_id, text=testo, parse_mode="HTML")
        mid = (ris.get("result") or {}).get("message_id")
        return (mid if isinstance(mid, int) else None), 0
    except urllib.error.HTTPError as e:
        corpo = {}
        try:
            corpo = json.loads(e.read() or b"{}")
        except Exception:
            pass
        if e.code == 429:
            attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
            return None, max(3, min(attesa, 60))
        print("avviso doppione non inviato: {} {}".format(e.code, corpo.get("description", "")))
        return None, 0
    except (urllib.error.URLError, OSError) as e:
        print("avviso doppione: rete ballerina ({})".format(e))
        return None, 5


def _modifica_avviso(testo: str, chat_id, mid: int) -> str:
    try:
        tg("editMessageText", chat_id=chat_id, message_id=int(mid), text=testo, parse_mode="HTML")
        return "ok"
    except urllib.error.HTTPError as e:
        corpo = {}
        try:
            corpo = json.loads(e.read() or b"{}")
        except Exception:
            pass
        desc = (corpo.get("description") or "").lower()
        if e.code == 429:
            attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
            return "429:{}".format(max(3, min(attesa, 60)))
        if "message is not modified" in desc:
            return "not_modified"
        return "error"
    except (urllib.error.URLError, OSError):
        return "retry"


def avvisa_doppione(msg: dict, s: dict, chat_id) -> None:
    """Scala il conteggio e raggruppa gli avvisi doppioni per utente invece di spammare la chat."""
    u = msg.get("from") or {}
    chi = str(u.get("id") or "")
    if chi not in s.get("in_attesa", {}):
        return
    dati = s["in_attesa"][chi]
    dati["video"] = max(0, int(dati.get("video", 0)) - 1)
    adesso = time.time()
    chiave = "{}:{}".format(chat_id, chi)
    avvisi = s.setdefault("avvisi_doppioni", {})
    voce = avvisi.get(chiave)
    u_min = {
        "id": u.get("id"),
        "first_name": u.get("first_name"),
        "username": u.get("username"),
    }
    if not voce:
        voce = {
            "chat": chat_id,
            "chi": chi,
            "u": u_min,
            "scartati": 0,
            "primo_dup": adesso,
            "ultimo_dup": adesso,
            "mid": None,
            "ultimo_invio": 0.0,
            "inviati_scartati": 0,
            "scadenza_del": 0.0,
        }
        avvisi[chiave] = voce
    else:
        voce["u"] = u_min
    voce["scartati"] = int(voce.get("scartati", 0)) + 1
    if not voce.get("primo_dup"):
        voce["primo_dup"] = adesso
    voce["ultimo_dup"] = adesso


def processa_avvisi_doppioni(s: dict) -> None:
    """Invia/aggiorna un solo messaggio riepilogativo per utente e lo cancella dopo 2 minuti."""
    global _AVVISO_RIPRESA
    avvisi = s.get("avvisi_doppioni") or {}
    if not avvisi:
        return
    adesso = time.time()
    for chiave, voce in list(avvisi.items()):
        chat_id = voce.get("chat")
        chi = str(voce.get("chi") or "")
        mid = voce.get("mid")

        if chi not in (s.get("in_attesa") or {}):
            if mid:
                _elimina_o_accoda(chat_id, int(mid), s)
            avvisi.pop(chiave, None)
            continue

        scartati = int(voce.get("scartati", 0))
        inviati = int(voce.get("inviati_scartati", 0))
        scadenza = float(voce.get("scadenza_del") or 0)

        if mid and scadenza and adesso >= scadenza and scartati <= inviati:
            _elimina_o_accoda(chat_id, int(mid), s)
            avvisi.pop(chiave, None)
            print("avviso doppioni {} rimosso dopo 2 min in {}".format(mid, chat_id))
            continue

        if scartati <= inviati:
            continue

        pausa_ok = adesso - float(voce.get("ultimo_dup") or 0) >= AVVISO_DEBOUNCE_SEC
        attesa_max_ok = float(voce.get("primo_dup") or 0) > 0 and (
            adesso - float(voce.get("primo_dup") or 0) >= AVVISO_MAX_ATTESA_SEC
        )
        if not (pausa_ok or attesa_max_ok):
            continue
        if adesso < _AVVISO_RIPRESA:
            continue

        testo = _testo_avviso_doppione(voce, s)
        if mid:
            if adesso - float(voce.get("ultimo_invio") or 0) < AVVISO_AGGIORNA_MIN_SEC:
                continue
            esito = _modifica_avviso(testo, chat_id, int(mid))
            if esito.startswith("429:"):
                _AVVISO_RIPRESA = adesso + int(esito.split(":", 1)[1])
                continue
            if esito in ("ok", "not_modified"):
                voce["ultimo_invio"] = adesso
                voce["inviati_scartati"] = scartati
                voce["scadenza_del"] = adesso + AVVISO_AUTO_ELIMINA_SEC
                voce["primo_dup"] = 0.0
                print("avviso doppioni {} aggiornato per {} ({} scartati)".format(mid, chi, scartati))
                continue
            if esito == "retry":
                continue
            voce["mid"] = None

        nuovo_mid, retry_after = _invia_avviso_non_bloccante(testo, chat_id)
        if retry_after:
            _AVVISO_RIPRESA = adesso + retry_after
            continue
        if nuovo_mid:
            voce["mid"] = nuovo_mid
            voce["ultimo_invio"] = adesso
            voce["inviati_scartati"] = scartati
            voce["scadenza_del"] = adesso + AVVISO_AUTO_ELIMINA_SEC
            voce["primo_dup"] = 0.0
            print("avviso doppioni {} inviato per {} ({} scartati)".format(nuovo_mid, chi, scartati))
        elif not mid:
            # evito loop infiniti se non posso scrivere in chat
            voce["inviati_scartati"] = scartati
            voce["primo_dup"] = 0.0
            avvisi.pop(chiave, None)


def _utente_min(u: dict | None, fallback_id=None) -> dict:
    u = u or {}
    return {
        "id": u.get("id") or fallback_id,
        "first_name": u.get("first_name"),
        "username": u.get("username"),
    }


def _notifica_soglia_raggiunta(chat_id, u: dict, obiettivo: int, s: dict) -> None:
    chi = str(u.get("id") or "")
    if chat_id and chi:
        (s.get("video_pregressi") or {}).pop("{}:{}".format(chat_id, chi), None)
        (s.get("bannati") or {}).pop(chi, None)
    if not chat_id:
        return
    testo = (
        "✅ Complimenti {}! Hai raggiunto la soglia di {} video e puoi restare nel gruppo."
        .format(menzione(u), obiettivo)
    )
    _invia(testo, chat_id)


def gestisci_privato(msg: dict, s: dict) -> None:
    """Riceve video in chat privata da qualsiasi utente: confronta con memoria, manda nuovi a Mio e ricambia 1:1."""
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    mid = msg.get("message_id")
    if not chat_id or not mid or e_arretrato(msg):
        return
    v = video_del_messaggio(msg)
    if not v:
        return
    ks = chiavi(v)
    if not ks:
        return
    uid = str((msg.get("from") or {}).get("id") or chat_id)

    inv_u = (s.get("scambi_inviati") or {}).get(uid) or {}
    inv_keys = set(inv_u.get("chiavi") or [])
    if any(k in inv_keys for k in ks):
        try:
            tg("sendMessage", chat_id=chat_id, text="Questo video te l'ho già inviato io! Mandamene altri nuovi per continuare lo scambio.")
        except Exception:
            pass
        return

    ricevuti = s.setdefault("scambi_ricevuti", {}).setdefault(uid, [])
    ricevuti_set = set(ricevuti)
    if any(k in ricevuti_set for k in ks):
        try:
            tg("sendMessage", chat_id=chat_id, text="Questo video me l'hai già mandato: inviamene altri diversi per ricambiare!")
        except Exception:
            pass
        return

    info_oggi = _scambio_giorno_info("scambi_oggi", uid, s)
    if int(info_oggi.get("n") or 0) >= SCAMBIO_MAX_GIORNO:
        s.setdefault("scambi_notifica_mezzanotte", {})[uid] = info_oggi["d"]
        adesso = time.time()
        if adesso - float(info_oggi.get("avv") or 0) >= 60:
            info_oggi["avv"] = adesso
            try:
                tg(
                    "sendMessage",
                    chat_id=chat_id,
                    text=(
                        "⏳ Hai raggiunto il limite massimo di {} video scambiabili per oggi.\n"
                        "Il timer si resetta a mezzanotte (tra {}): riprova dopo le 00:00!"
                    ).format(SCAMBIO_MAX_GIORNO, _tempo_a_mezzanotte()),
                )
            except Exception:
                pass
        return

    for k in ks:
        if k not in ricevuti_set:
            ricevuti.append(k)
            ricevuti_set.add(k)
    if len(ricevuti) > 5000:
        del ricevuti[:len(ricevuti) - 5000]

    doppio = next((k for k in ks if k in s["visti"]), None)
    firma = None
    if doppio is None:
        doppio = _doppione_forte_senza_firma(v, s)
    if doppio is None:
        firma = firma_thumbnail(v)
        doppio = trova_quasi_doppione(v, s, firma)

    if doppio is None:
        oggi = date.today().isoformat()
        for k in ks:
            s["visti"][k] = {"d": oggi, "m": mid, "c": chat_id, "priv": True}
        registra_meta_video(v, s, firma)
        protetto = bool(msg.get("has_protected_content") or chat.get("has_protected_content"))
        if not protetto:
            accoda_inoltro(msg, s, chat_id, ks=ks)
    else:
        print("video privato {} gia in memoria ({}), non inviato a Mio".format(mid, doppio))

    info_oggi["n"] = int(info_oggi.get("n") or 0) + 1
    if info_oggi["n"] >= SCAMBIO_MAX_GIORNO:
        s.setdefault("scambi_notifica_mezzanotte", {})[uid] = info_oggi["d"]
    attesa = s.setdefault("scambi_attesa", {})
    attesa[uid] = int(attesa.get(uid) or 0) + 1
    (s.get("scambi_avviso") or {}).pop(uid, None)


def gestisci(msg: dict, s: dict) -> None:
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id or e_arretrato(msg):
        return
    if chat.get("type") == "private":
        gestisci_privato(msg, s)
        return
    if _e_fonte_esclusa(chat_id, s):
        return
    v = video_del_messaggio(msg)
    if not v:
        return
    ks = chiavi(v)
    if not ks:
        return
    doppio = next((k for k in ks if k in s["visti"]), None)
    firma = None
    if doppio is None:
        doppio = _doppione_forte_senza_firma(v, s)
    if doppio is None:
        firma = firma_thumbnail(v)
        doppio = trova_quasi_doppione(v, s, firma)
    protetto = bool(msg.get("has_protected_content") or chat.get("has_protected_content"))
    if _e_destinazione_inoltro(chat_id, s):
        if doppio is None:
            for k in ks:
                s["visti"][k] = {"d": date.today().isoformat(), "m": msg.get("message_id"), "c": chat_id}
            registra_meta_video(v, s, firma)
        if not protetto:
            _indicizza_video_mio(chat_id, msg.get("message_id"), ks, s)
        return
    if doppio is None:
        # primo esemplare: lo tengo in memoria e lo metto in coda inoltro (non bloccante)
        for k in ks:
            s["visti"][k] = {"d": date.today().isoformat(), "m": msg.get("message_id"), "c": chat_id}
        registra_meta_video(v, s, firma)
        u_msg = msg.get("from") or {}
        u_id = str(u_msg.get("id") or "")
        if u_id in s.get("in_attesa", {}) and _bot_puo_bannare(chat_id, s):
            dati_attesa = s["in_attesa"][u_id]
            if dati_attesa.get("chat") in (None, chat_id):
                obiettivo = int((s.get("regola") or {}).get("video", 10))
                if int(dati_attesa.get("video", 0)) >= obiettivo:
                    s["in_attesa"].pop(u_id, None)
                    print("utente {} ha completato i {} video ed e' salvo".format(u_id, obiettivo))
                    _notifica_soglia_raggiunta(chat_id, _utente_min(u_msg, u_id), obiettivo, s)
                else:
                    t_video = float(msg.get("date") or time.time())
                    dati_attesa["t"] = max(float(dati_attesa.get("t") or 0), t_video)
                    print(
                        "utente {} ha inviato un video valido ({}/{}): timer riavviato"
                        .format(u_id, int(dati_attesa.get("video", 0)), obiettivo)
                    )
        if protetto:
            print("video {} in {} ha protezione salvataggio: salvato in memoria ma non inoltrabile".format(
                msg.get("message_id"), chat_id))
        else:
            accoda_inoltro(msg, s, chat_id, ks=ks)
        return
    # doppione: se ho i permessi cancello, se sono membro normale lo salto in silenzio
    if not _bot_e_moderatore(chat_id, s):
        print("doppione ignorato in solo-inoltro {} (msg {}, motivo {})".format(chat_id, msg.get("message_id"), doppio))
        return
    if _elimina_o_accoda(chat_id, msg.get("message_id"), s):
        s["cancellati"] += 1
        print("doppione cancellato in chat {} (msg {}, motivo {})".format(chat_id, msg.get("message_id"), doppio))
        avvisa_doppione(msg, s, chat_id)


def ricorda_nome(msg: dict, s: dict) -> None:
    """Tiene da parte id e nome utente di chi scrive, per poterlo riammettere dopo."""
    u = msg.get("from") or {}
    uid = u.get("id")
    nome = u.get("username")
    if not uid:
        return
    if (msg.get("chat") or {}).get("type") == "private" and not _e_proprietario_privato(uid, s):
        return
    nomi = s.setdefault("nomi", {})
    nomi[str(uid)] = (nome or "").lower()
    if len(nomi) > 3000:
        for k in list(nomi)[:500]:
            nomi.pop(k, None)


def annota_chat(msg: dict, s: dict) -> None:
    c = msg.get("chat") or {}
    if c.get("id"):
        if c.get("type") == "private" and not _e_proprietario_privato(c["id"], s):
            return
        if _e_fonte_esclusa(c["id"], s):
            return
        titolo = c.get("title") or c.get("first_name") or ""
        tipo = c.get("type")
        if tipo == "channel" and not (_e_destinazione_inoltro(c["id"], s) or _e_nome_destinazione(titolo)):
            return
        s["chats"][str(c["id"])] = {"titolo": titolo, "tipo": tipo}
        if tipo in ("group", "supergroup", "channel"):
            _assicura_mio_destinazione(c["id"], titolo, s)


def nome_utente(u: dict) -> str:
    nome = u.get("first_name") or u.get("username") or "amico"
    return nome


def menzione(u: dict) -> str:
    """Tag che funziona anche se l'utente non ha username."""
    from html import escape
    return '<a href="tg://user?id={}">{}</a>'.format(u.get("id"), escape(nome_utente(u)))


CAMPI_MEDIA = (
    "video", "photo", "animation", "video_note",
    "document", "audio", "voice", "sticker",
    "paid_media", "story",
)

CAMPI_SERVIZIO = (
    "new_chat_members", "left_chat_member", "new_chat_title",
    "new_chat_photo", "delete_chat_photo", "group_chat_created",
    "supergroup_chat_created", "channel_chat_created",
    "message_auto_delete_timer_changed", "migrate_to_chat_id",
    "migrate_from_chat_id", "pinned_message", "invoice",
    "successful_payment", "users_shared", "chat_shared",
    "connected_website", "write_access_allowed",
    "proximity_alert_triggered", "boost_added",
    "chat_background_set", "forum_topic_created",
    "forum_topic_edited", "forum_topic_closed",
    "forum_topic_reopened", "general_forum_topic_hidden",
    "general_forum_topic_unhidden", "giveaway_created",
    "giveaway_started", "giveaway_completed",
    "video_chat_scheduled", "video_chat_started",
    "video_chat_ended", "video_chat_participants_invited",
    "web_app_data",
)


def ha_media(msg: dict) -> bool:
    return any(msg.get(k) for k in CAMPI_MEDIA)


def e_servizio(msg: dict) -> bool:
    if ha_media(msg):
        return False
    return any(msg.get(k) is not None for k in CAMPI_SERVIZIO)


def _invia(testo: str, chat_id) -> int | None:
    """Manda un messaggio e, se Telegram frena, aspetta e riprova una volta."""
    for tentativo in (1, 2):
        try:
            ris = tg("sendMessage", chat_id=chat_id, text=testo, parse_mode="HTML")
            mid = (ris.get("result") or {}).get("message_id")
            return mid if isinstance(mid, int) else None
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            if e.code == 429 and tentativo == 1:
                attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
                attesa = max(2, min(attesa, 60))
                print("benvenuto: aspetto {} s".format(attesa))
                time.sleep(attesa)
                continue
            print("benvenuto non inviato: {} {}".format(e.code, corpo.get("description", "")))
            return None
        except (urllib.error.URLError, OSError) as e:
            print("benvenuto: rete ballerina ({})".format(e))
            return None
    return None


def _recupera_video_pregressi(chat_id, chi: str, s: dict) -> int:
    chiave = "{}:{}".format(chat_id, chi)
    prog = (s.get("video_pregressi") or {}).pop(chiave, None)
    ban = (s.get("bannati") or {}).pop(chi, None)
    if prog and int(prog.get("video", 0)) > 0:
        return int(prog["video"])
    if ban and str(ban.get("chat")) == str(chat_id) and int(ban.get("video", 0)) > 0:
        return int(ban["video"])
    return 0


def benvenuto(msg: dict, s: dict) -> None:
    """Saluta i nuovi arrivati in italiano, somma eventuali video pregressi post-ban e avvia il timer."""
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id or _e_destinazione_inoltro(chat_id, s) or _e_fonte_esclusa(chat_id, s) or not _bot_puo_bannare(chat_id, s):
        return
    esclusi = s.get("esclusi") or {}
    tutti_nuovi = [u for u in (msg.get("new_chat_members") or []) if not u.get("is_bot")]
    for u in tutti_nuovi:
        uid = u.get("id")
        if uid and u.get("username"):
            s.setdefault("nomi", {})[str(uid)] = (u.get("username") or "").lower()
    nuovi = [u for u in tutti_nuovi if str(u.get("id")) not in esclusi]
    if not nuovi:
        return
    video = int(s["regola"]["video"])
    minuti = int(s["regola"]["minuti"])
    t_ingresso = float(msg.get("date") or time.time())

    da_salutare_nuovi = []
    for u in nuovi:
        chi = str(u.get("id"))
        prev = _recupera_video_pregressi(chat_id, chi, s)
        if prev >= video:
            _invia(
                "✅ Bentornato {}! Con i {} video già inviati in precedenza hai raggiunto la soglia di {} video e puoi restare nel gruppo."
                .format(menzione(u), prev, video),
                chat_id,
            )
            print("bentornato {} gia oltre soglia ({}/{})".format(chi, prev, video))
            continue
        s["in_attesa"][chi] = {
            "t": t_ingresso,
            "video": prev,
            "chat": chat_id,
            "u": _utente_min(u, chi),
        }
        if prev > 0:
            rimasti = video - prev
            frase_rim = "te ne manca ancora 1" if rimasti == 1 else "te ne mancano ancora {}".format(rimasti)
            mid_benv = _invia(
                "Bentornato {}! 🎬 Avevi già inviato {} video: {} entro {} minuti per restare nel gruppo (il timer riparte ad ogni video valido)!"
                .format(menzione(u), prev, frase_rim, minuti),
                chat_id,
            )
            if mid_benv:
                s.setdefault("benvenuti_da_cancellare", []).append({
                    "chat": chat_id, "mid": mid_benv, "t": time.time(),
                })
            print("bentornato {} con {} video pregressi (mancano {})".format(chi, prev, rimasti))
        else:
            da_salutare_nuovi.append(u)

    if not da_salutare_nuovi:
        return
    if len(da_salutare_nuovi) == 1:
        u = da_salutare_nuovi[0]
        mid_benv = _invia(
            "Benvenuto {}! 🎬 Se non mandi {} video entro {} minuti ti caccio fuori (il timer riparte da capo ad ogni video valido)!"
            .format(menzione(u), video, minuti),
            chat_id,
        )
        if mid_benv:
            s.setdefault("benvenuti_da_cancellare", []).append({
                "chat": chat_id, "mid": mid_benv, "t": time.time(),
            })
        print("benvenuto a {}".format(u.get("id")))
        return

    # entrati in tanti: un messaggio ogni 20 persone, per non farsi bloccare da Telegram
    for i in range(0, len(da_salutare_nuovi), 20):
        gruppo = da_salutare_nuovi[i:i + 20]
        nomi = ", ".join(menzione(u) for u in gruppo)
        mid_benv = _invia(
            "Benvenuti {}! 🎬 Se non mandate {} video entro {} minuti vi caccio fuori (il timer riparte da capo ad ogni video valido)!"
            .format(nomi, video, minuti),
            chat_id,
        )
        if mid_benv:
            s.setdefault("benvenuti_da_cancellare", []).append({
                "chat": chat_id, "mid": mid_benv, "t": time.time(),
            })
        time.sleep(1)
        print("benvenuto a {} nuovi".format(len(gruppo)))


_BENVENUTI_RIPRESA = 0.0


def cancella_benvenuti_scaduti(s: dict) -> None:
    """Cancella i messaggi di benvenuto trascorsi 6 minuti (360 s) dall'invio."""
    global _BENVENUTI_RIPRESA
    if time.time() < _BENVENUTI_RIPRESA:
        return
    coda = s.get("benvenuti_da_cancellare") or []
    if not coda:
        return
    adesso = time.time()
    rimasti = []
    modificato = False
    for idx, voce in enumerate(coda):
        t_invio = float(voce.get("t") or 0)
        if adesso - t_invio < BENVENUTO_AUTO_ELIMINA_SEC:
            rimasti.append(voce)
            continue
        chat_id = voce.get("chat")
        mid = voce.get("mid")
        if not chat_id or not mid:
            modificato = True
            continue
        try:
            tg("deleteMessage", chat_id=chat_id, message_id=int(mid))
            print("benvenuto {} cancellato dopo 6 min in {}".format(mid, chat_id))
            modificato = True
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            if e.code == 429:
                attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
                _BENVENUTI_RIPRESA = time.time() + max(5, min(attesa, 60))
                rimasti.extend(coda[idx:])
                modificato = True
                break
            print("benvenuto {} non cancellato ({}): {}".format(mid, e.code, corpo.get("description", "")))
            modificato = True
        except (urllib.error.URLError, OSError) as e:
            print("rete ballerina mentre cancellavo benvenuto {}: {}".format(mid, e))
            rimasti.extend(coda[idx:])
            modificato = True
            break
    if modificato:
        s["benvenuti_da_cancellare"] = rimasti


def conta_video(msg: dict, s: dict) -> None:
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id or _e_destinazione_inoltro(chat_id, s) or _e_fonte_esclusa(chat_id, s) or not _bot_puo_bannare(chat_id, s):
        return
    u_msg = msg.get("from") or {}
    chi = str(u_msg.get("id") or "")
    if chi not in s["in_attesa"]:
        return
    if s["in_attesa"][chi].get("chat") not in (None, chat_id):
        return
    if not video_del_messaggio(msg):
        return
    dati = s["in_attesa"][chi]
    t_video = float(msg.get("date") or time.time())
    dati["video"] = int(dati.get("video", 0)) + 1
    dati["ultimo_msg"] = t_video
    dati["u"] = _utente_min(u_msg, chi)
    if not s.get("attivo", True):
        dati["t"] = max(float(dati.get("t") or 0), t_video)


def controlla_scadenze(s: dict) -> None:
    """Caccia chi non ha mandato abbastanza video nel tempo previsto, salvando i video già inviati."""
    adesso = time.time()
    video = int(s["regola"]["video"])
    minuti = int(s["regola"]["minuti"])
    for chi, dati in list(s["in_attesa"].items()):
        contati = int(dati.get("video", 0))
        chat_id = dati.get("chat")
        if chat_id and str(chat_id) in (s.get("bot_ruolo") or {}) and not _bot_puo_bannare(chat_id, s):
            continue
        if contati >= video:
            s["in_attesa"].pop(chi, None)
            _notifica_soglia_raggiunta(chat_id, _utente_min(dati.get("u"), chi), video, s)
            continue
        if adesso - float(dati.get("t", 0)) < minuti * 60 + 30:
            continue
        try:
            tg("banChatMember", chat_id=chat_id, user_id=int(chi))
            oggi = date.today().isoformat()
            s.setdefault("bannati", {})[chi] = {"il": oggi, "chat": chat_id, "video": contati}
            if contati > 0 and chat_id:
                s.setdefault("video_pregressi", {})["{}:{}".format(chat_id, chi)] = {
                    "video": contati,
                    "il": oggi,
                }
            print("cacciato {} ({}/{} video): salvati {} video se rientra".format(chi, contati, video, contati))
        except urllib.error.HTTPError as e:
            print("non riesco a cacciare {}: {}".format(chi, e.code))
        s["in_attesa"].pop(chi, None)


_INOLTRO_RIPRESA = 0.0
INOLTRO_MAX_LOTE = 5
_PROSSIMO_INOLTRO: dict[str, float] = {}  # destinazione -> quando puo ricevere la prossima copia
_SCAMBIO_RIPRESA = 0.0
SCAMBIO_MAX_LOTE = 20  # tetto per giro, un video per utente (rotazione equa)
PAUSA_SCAMBIO = 1.0  # ~1 messaggio/s nella stessa chat privata (limite Telegram)
_PROSSIMO_SCAMBIO: dict[str, float] = {}  # utente -> quando puo ricevere il prossimo video
_SCAMBIO_ULTIMO_UID = ""  # ultimo utente servito: il giro dopo riparte dal successivo
_BUDGET_CODE_SEC = 2.0  # tempo massimo per giro nelle code, poi si torna a getUpdates


def _indicizza_video_mio(dest_id, mid: int | None, ks: list[str], s: dict) -> bool:
    if not dest_id or not mid or not _e_destinazione_inoltro(dest_id, s):
        return False
    archivio = s.setdefault("archivio_mio", [])
    keys = [str(k) for k in (ks or []) if k][:10]
    cm = (str(dest_id), int(mid))
    for voce in archivio:
        if (str(voce.get("c")), int(voce.get("m") or 0)) == cm:
            esistenti = set(voce.get("k") or [])
            for k in keys:
                if k not in esistenti:
                    voce.setdefault("k", []).append(k)
                    esistenti.add(k)
            return False
    archivio.append({"c": dest_id, "m": int(mid), "k": keys})
    if len(archivio) > 25000:
        del archivio[:len(archivio) - 25000]
    return True


def _bootstrap_archivio_mio(s: dict) -> int:
    """Importa in archivio_mio i video gia registrati in visti che provengono direttamente da Mio."""
    per_msg: dict[tuple[str, int], tuple[object, list[str]]] = {}
    for k, info in (s.get("visti") or {}).items():
        if not isinstance(info, dict):
            continue
        cid = info.get("c")
        mid = info.get("m")
        if cid and isinstance(mid, int) and _e_destinazione_inoltro(cid, s):
            cm = (str(cid), mid)
            if cm not in per_msg:
                per_msg[cm] = (cid, [])
            per_msg[cm][1].append(str(k))
    aggiunti = 0
    for (_cs, mid), (cid, keys) in per_msg.items():
        if _indicizza_video_mio(cid, mid, keys, s):
            aggiunti += 1
    return aggiunti


def _prossimo_video_per_utente(uid: str, s: dict) -> dict | None:
    inv = (s.get("scambi_inviati") or {}).get(uid) or {}
    sent_mids = set(inv.get("mids") or [])
    sent_keys = set(inv.get("chiavi") or [])
    recv_keys = set((s.get("scambi_ricevuti") or {}).get(uid) or [])
    evita_keys = sent_keys | recv_keys
    for voce in (s.get("archivio_mio") or []):
        cid = voce.get("c")
        mid = voce.get("m")
        if not cid or not mid or not _e_destinazione_inoltro(cid, s):
            continue
        cm = "{}:{}".format(cid, mid)
        if cm in sent_mids:
            continue
        v_keys = voce.get("k") or []
        if any(k in evita_keys for k in v_keys):
            continue
        return voce
    return None


def _oggi_italia() -> str:
    return datetime.now(TZ_ITALIA).date().isoformat()


def _tempo_a_mezzanotte() -> str:
    adesso = datetime.now(TZ_ITALIA)
    mezzanotte = datetime.combine(adesso.date() + timedelta(days=1), datetime.min.time(), tzinfo=TZ_ITALIA)
    sec = max(60, int((mezzanotte - adesso).total_seconds()))
    ore, rem = divmod(sec, 3600)
    minuti = rem // 60
    if ore > 0:
        return "{}h {}m".format(ore, minuti)
    return "{}m".format(max(1, minuti))


def _scambio_giorno_info(campo: str, uid: str, s: dict) -> dict:
    oggi = _oggi_italia()
    mappa = s.setdefault(campo, {})
    voce = mappa.get(uid)
    if not isinstance(voce, dict) or voce.get("d") != oggi:
        voce = {"d": oggi, "n": 0}
        mappa[uid] = voce
    return voce


_MEZZANOTTE_RIPRESA = 0.0


def processa_notifiche_mezzanotte(s: dict) -> None:
    """Invia l'avviso di reset a mezzanotte solo a chi ha raggiunto il limite giornaliero nella giornata precedente."""
    global _MEZZANOTTE_RIPRESA
    if time.time() < _MEZZANOTTE_RIPRESA:
        return
    notifiche = s.get("scambi_notifica_mezzanotte") or {}
    if not notifiche:
        return
    oggi_d = date.fromisoformat(_oggi_italia())
    fatti = 0
    for uid, giorno_str in list(notifiche.items()):
        if fatti >= 20:
            break
        try:
            giorno_d = date.fromisoformat(str(giorno_str))
        except ValueError:
            notifiche.pop(uid, None)
            continue
        diff = (oggi_d - giorno_d).days
        if diff <= 0:
            continue
        if diff > 2:
            notifiche.pop(uid, None)
            continue
        try:
            tg(
                "sendMessage",
                chat_id=int(uid),
                text=(
                    "🕛 È mezzanotte! Il limite giornaliero si è azzerato: "
                    "ora puoi tornare a scambiare altri {} video."
                ).format(SCAMBIO_MAX_GIORNO),
            )
            notifiche.pop(uid, None)
            fatti += 1
            time.sleep(0.15)
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            desc = (corpo.get("description") or "").lower()
            if e.code == 429:
                attesa_sec = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
                _MEZZANOTTE_RIPRESA = time.time() + max(3, min(attesa_sec, 60))
                return
            if e.code in (400, 403) or "blocked" in desc or "deactivated" in desc or "chat not found" in desc:
                notifiche.pop(uid, None)
            else:
                print("notifica mezzanotte fallita per {}: {} {}".format(uid, e.code, desc))
                notifiche.pop(uid, None)
        except (urllib.error.URLError, OSError):
            return


def _utente_ha_scambio_disponibile(s: dict) -> bool:
    if not (s.get("archivio_mio") or []):
        return False
    for uid, dovuti in (s.get("scambi_attesa") or {}).items():
        if int(dovuti or 0) <= 0:
            continue
        if int(_scambio_giorno_info("scambi_inviati_oggi", str(uid), s).get("n") or 0) >= SCAMBIO_MAX_GIORNO:
            continue
        return True
    return False

def processa_scambi(s: dict) -> None:
    """Invia agli utenti in chat privata lo stesso numero di video ricevuti, pescandoli sempre diversi da Mio.

    Rotazione equa: al massimo un video per utente per giro, ripartendo ogni
    volta dall'utente dopo l'ultimo servito, e ~1 s tra invii allo stesso
    utente senza mai dormire (si pianifica con _PROSSIMO_SCAMBIO).
    """
    global _SCAMBIO_RIPRESA, _SCAMBIO_ULTIMO_UID
    adesso = time.time()
    if adesso < _SCAMBIO_RIPRESA:
        return
    attesa = s.get("scambi_attesa") or {}
    if not attesa:
        return
    archivio = s.get("archivio_mio") or []
    uids = [str(u) for u in attesa]
    if _SCAMBIO_ULTIMO_UID in uids:
        i = uids.index(_SCAMBIO_ULTIMO_UID)
        uids = uids[i + 1:] + uids[:i + 1]
    fatti = 0
    scadenza = adesso + _BUDGET_CODE_SEC
    for uid in uids:
        if fatti >= SCAMBIO_MAX_LOTE or time.time() >= scadenza:
            break
        if adesso < _PROSSIMO_SCAMBIO.get(uid, 0.0):
            continue
        n_dovuti = int(attesa.get(uid) or 0)
        if n_dovuti <= 0:
            attesa.pop(uid, None)
            continue
        inv_oggi = _scambio_giorno_info("scambi_inviati_oggi", uid, s)
        if int(inv_oggi.get("n") or 0) >= SCAMBIO_MAX_GIORNO:
            _PROSSIMO_SCAMBIO[uid] = adesso + 60
            if not inv_oggi.get("avv"):
                inv_oggi["avv"] = True
                try:
                    tg(
                        "sendMessage",
                        chat_id=int(uid),
                        text=(
                            "⏳ Hai raggiunto il limite di {} video scambiati per oggi.\n"
                            "Il timer si resetta a mezzanotte (tra {}): i restanti {} video te li mando dopo le 00:00!"
                        ).format(SCAMBIO_MAX_GIORNO, _tempo_a_mezzanotte(), n_dovuti),
                    )
                except Exception:
                    pass
            continue
        inv = s.setdefault("scambi_inviati", {}).setdefault(uid, {"mids": [], "chiavi": [], "tot": 0})
        inv.setdefault("mids", [])
        inv.setdefault("chiavi", [])
        for _tentativo in range(3):  # migrazione chat / video non copiabile: riprova subito
            voce = _prossimo_video_per_utente(uid, s)
            if voce is None:
                _PROSSIMO_SCAMBIO[uid] = adesso + 30  # archivio esaurito: ricontrolla tra poco
                ultimo_avv = (s.get("scambi_avviso") or {}).get(uid)
                if ultimo_avv != len(archivio):
                    try:
                        tg("sendMessage", chat_id=int(uid), text=(
                            "Ho ricevuto i tuoi video ✅ Al momento non ci sono altri video nuovi nel canale Mio da inviarti: appena ne arrivano te li mando subito!"
                        ))
                    except Exception:
                        pass
                    s.setdefault("scambi_avviso", {})[uid] = len(archivio)
                break
            try:
                tg("copyMessage", chat_id=int(uid), from_chat_id=voce["c"], message_id=int(voce["m"]))
                cm = "{}:{}".format(voce["c"], voce["m"])
                if cm not in inv["mids"]:
                    inv["mids"].append(cm)
                es_k = set(inv["chiavi"])
                for k in (voce.get("k") or []):
                    if k not in es_k:
                        inv["chiavi"].append(k)
                        es_k.add(k)
                inv["tot"] = int(inv.get("tot") or 0) + 1
                inv_oggi["n"] = int(inv_oggi.get("n") or 0) + 1
                n_dovuti -= 1
                fatti += 1
                if n_dovuti > 0:
                    attesa[uid] = n_dovuti
                else:
                    attesa.pop(uid, None)
                (s.get("scambi_avviso") or {}).pop(uid, None)
                _PROSSIMO_SCAMBIO[uid] = time.time() + PAUSA_SCAMBIO
                _SCAMBIO_ULTIMO_UID = uid
                print("scambio inviato a {} (mio msg {})".format(uid, voce["m"]))
                break
            except urllib.error.HTTPError as e:
                corpo = {}
                try:
                    corpo = json.loads(e.read() or b"{}")
                except Exception:
                    pass
                desc = (corpo.get("description") or "").lower()
                if e.code == 429:
                    attesa_sec = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
                    _SCAMBIO_RIPRESA = time.time() + max(3, min(attesa_sec, 60))
                    print("scambi: limite Telegram, riprendo tra {} s".format(attesa_sec))
                    return
                if "blocked" in desc or "deactivated" in desc or "can't initiate" in desc:
                    attesa.pop(uid, None)
                    print("scambio annullato per {} ({})".format(uid, desc))
                    break
                nuovo_cid = (corpo.get("parameters") or {}).get("migrate_to_chat_id")
                if nuovo_cid:
                    _migra_chat_supergruppo(voce["c"], nuovo_cid, s)
                    continue
                if e.code == 403 or (e.code == 400 and ("not found" in desc or "invalid" in desc or "forwarded" in desc or "protected" in desc)):
                    s["archivio_mio"] = [
                        v for v in archivio
                        if not (str(v.get("c")) == str(voce.get("c")) and int(v.get("m") or 0) == int(voce.get("m") or 0))
                    ]
                    archivio = s["archivio_mio"]
                    print("rimosso video non copiabile da archivio_mio ({}:{}): {}".format(voce.get("c"), voce.get("m"), desc))
                    continue
                print("scambio fallito verso {}: {} {}".format(uid, e.code, desc))
                break
            except (urllib.error.URLError, OSError) as e:
                print("rete ballerina in processa_scambi: {}".format(e))
                return

def accoda_inoltro(msg: dict, s: dict, origine, ks: list[str] | None = None) -> None:
    """Mette in coda il video per inoltrarlo a blocchi senza bloccare la lettura dei messaggi."""
    mid = msg.get("message_id")
    if not mid:
        return
    coda = s.setdefault("coda_inoltro", [])
    chiavi_v = [str(k) for k in (ks or []) if k][:10]
    for destinazione in list(s.get("inoltra_a") or []):
        if str(destinazione) != str(origine):
            coda.append({"d": destinazione, "f": origine, "m": mid, "k": chiavi_v})
    if len(coda) > 2000:
        del coda[:len(coda) - 2000]


def processa_inoltri(s: dict) -> None:
    """Inoltra le copie dovute senza dormire: ~3 s tra copie alla stessa destinazione
    (limite gruppo 20/min) pianificati con _PROSSIMO_INOLTRO, cosi getUpdates resta reattivo."""
    global _INOLTRO_RIPRESA
    adesso = time.time()
    if adesso < _INOLTRO_RIPRESA:
        return
    coda = s.get("coda_inoltro") or []
    if not coda:
        return
    fatti = 0
    scadenza = adesso + _BUDGET_CODE_SEC
    while fatti < INOLTRO_MAX_LOTE and time.time() < scadenza:
        voce = next((v for v in coda if adesso >= _PROSSIMO_INOLTRO.get(str(v.get("d")), 0.0)), None)
        if voce is None:
            break
        try:
            ris = tg("copyMessage", chat_id=voce["d"], from_chat_id=voce["f"], message_id=voce["m"])
            new_mid = (ris.get("result") or {}).get("message_id")
            if isinstance(new_mid, int) and _e_destinazione_inoltro(voce["d"], s):
                _indicizza_video_mio(voce["d"], new_mid, voce.get("k") or [], s)
            coda.remove(voce)
            fatti += 1
            _PROSSIMO_INOLTRO[str(voce["d"])] = time.time() + PAUSA_INOLTRO
            print("inoltrato a {}".format(voce["d"]))
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            if e.code == 429:
                attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 15)
                _INOLTRO_RIPRESA = time.time() + max(5, min(attesa, 90))
                print("troppi inoltri, riprendo tra {} s (restano {})".format(attesa, len(coda)))
                return
            nuovo_cid = (corpo.get("parameters") or {}).get("migrate_to_chat_id")
            if nuovo_cid:
                _migra_chat_supergruppo(voce["d"], nuovo_cid, s)
                _PROSSIMO_INOLTRO[str(voce["d"])] = time.time() + PAUSA_INOLTRO
                continue
            print("inoltro fallito verso {}: {} {}".format(voce["d"], e.code, corpo.get("description", "")))
            coda.remove(voce)
            _PROSSIMO_INOLTRO[str(voce["d"])] = time.time() + PAUSA_INOLTRO
        except (urllib.error.URLError, OSError) as e:
            print("rete ballerina mentre inoltravo: {}".format(e))
            return

_COPIATI_GIRO = 0
_RIPRESA = 0.0  # quando il recupero puo riprovare dopo un 429


def avvia_recupero(msg: dict, s: dict) -> None:
    """Mette in coda i video gia visti in questa chat per ricopiarli nelle destinazioni."""
    chat_id = (msg.get("chat") or {}).get("id")
    ids = sorted({int(v["m"]) for v in s["visti"].values()
                  if v.get("c") == chat_id and isinstance(v.get("m"), int)})
    if not ids:
        tg("sendMessage", chat_id=chat_id,
           text="Non ho video in memoria per questa chat: non posso recuperarli.")
        return
    s["recupero"] = {"chat": chat_id, "coda": ids, "pos": 0, "copiati": 0}
    salva(s, forza=True)
    tg("sendMessage", chat_id=chat_id,
       text="Recupero avviato: {} video da ricopiare, a piccoli blocchi. "
            "Scrivi /annulla per fermarmi.".format(len(ids)))


def recupero(s: dict) -> None:
    """Ricopia a blocchi i video in coda senza dormire: rispetta la stessa
    spaziatura per destinazione degli inoltri (_PROSSIMO_INOLTRO)."""
    global _COPIATI_GIRO, _RIPRESA
    adesso = time.time()
    if adesso < _RIPRESA:
        return
    r = s.get("recupero")
    if not r:
        return
    destinazioni = [d for d in (s.get("inoltra_a") or []) if str(d) != str(r["chat"])]
    if not destinazioni:
        return
    coda = r.get("coda") or []
    fatti_giro = 0
    scadenza = adesso + _BUDGET_CODE_SEC
    while r["pos"] < len(coda) and _COPIATI_GIRO < RECUPERO_MAX_GIRO and fatti_giro < 3 and time.time() < scadenza:
        if any(adesso < _PROSSIMO_INOLTRO.get(str(d), 0.0) for d in destinazioni):
            break  # qualche destinazione non e ancora dovuta: si torna a getUpdates
        mid = coda[r["pos"]]
        for dest in destinazioni:
            try:
                ris = tg("copyMessage", chat_id=dest, from_chat_id=r["chat"], message_id=mid)
                new_mid = (ris.get("result") or {}).get("message_id")
                if isinstance(new_mid, int) and _e_destinazione_inoltro(dest, s):
                    _indicizza_video_mio(dest, new_mid, [], s)
                r["copiati"] = r.get("copiati", 0) + 1
                _COPIATI_GIRO += 1
                _PROSSIMO_INOLTRO[str(dest)] = time.time() + PAUSA_INOLTRO
                print("recuperato msg {} -> {}".format(mid, dest))
            except urllib.error.HTTPError as e:
                corpo = {}
                try:
                    corpo = json.loads(e.read() or b"{}")
                except Exception:
                    pass
                if e.code == 429:
                    attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 20)
                    _RIPRESA = time.time() + max(5, min(attesa, 120))
                    print("recupero: troppi invii, riprendo tra {} s".format(attesa))
                    salva(s)
                    return
                print("recupero: salto msg {} ({})".format(mid, e.code))
        r["pos"] += 1
        fatti_giro += 1
    if r["pos"] >= len(coda):
        print("recupero finito: {} video".format(r.get("copiati", 0)))
        s.pop("recupero", None)
        salva(s, forza=True)
    else:
        salva(s)

COMANDI_MENU = [
    {"command": "menu", "description": "Apri il pannello di controllo"},
    {"command": "stato", "description": "Memoria video, pronti in Mio e scambi"},
    {"command": "sbannatutti", "description": "Sblocca tutti gli utenti bannati dal bot"},
    {"command": "sbannami", "description": "Sblocca te stesso da Mio (solo proprietario)"},
]


COMANDI_PUBBLICI = [
    {"command": "start", "description": "Inizia lo scambio video"},
]


def registra_comandi(s: dict | None = None) -> None:
    for scope_del in (
        {"type": "default"},
        {"type": "all_group_chats"},
        {"type": "all_chat_administrators"},
    ):
        try:
            tg("deleteMyCommands", scope=json.dumps(scope_del))
        except Exception:
            pass
    try:
        tg(
            "setMyCommands",
            commands=json.dumps(COMANDI_PUBBLICI, ensure_ascii=False),
            scope=json.dumps({"type": "all_private_chats"}),
        )
    except Exception as e:
        print("setMyCommands (pubblici): {}".format(e))
    owners = sorted(_proprietari_privati(s)) if s is not None else []
    for oid in owners:
        try:
            tg(
                "setMyCommands",
                commands=json.dumps(COMANDI_PUBBLICI + COMANDI_MENU, ensure_ascii=False),
                scope=json.dumps({"type": "chat", "chat_id": int(oid)}),
            )
        except Exception as e:
            print("setMyCommands ({}): {}".format(oid, e))


def tastiera_privata() -> dict:
    return {
        "keyboard": [
            [{"text": "🎛 Menu"}, {"text": "📊 Stato"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def _testo_menu(s: dict) -> str:
    dests = list(s.get("inoltra_a") or [])
    dest_str = ", ".join(_etichetta_chat(d, s) for d in dests) if dests else "nessuna (usa /destinazione ID)"
    coda_n = len(s.get("coda_inoltro") or [])
    arch_n = sum(1 for v in (s.get("archivio_mio") or []) if _e_destinazione_inoltro(v.get("c"), s))
    scambi_tot = sum(int((v or {}).get("tot") or 0) for v in (s.get("scambi_inviati") or {}).values())
    riga_coda = "\nIn coda verso Mio: <b>{}</b>".format(coda_n) if coda_n > 0 else ""
    return (
        "<b>🎛 Pannello Scambio Video (Mio)</b>\n"
        "Stato: <b>{}</b> · Video in memoria: <b>{}</b>\n"
        "Destinazione: <b>{}</b>\n"
        "Pronti in Mio: <b>{}</b> · Scambi fatti: <b>{}</b>{}"
    ).format(
        "attivo ✅" if s.get("attivo", True) else "spento ⏸",
        len(s.get("visti") or {}),
        dest_str,
        arch_n,
        scambi_tot,
        riga_coda,
    )


def _markup_menu(s: dict) -> dict:
    coda_n = len(s.get("coda_inoltro") or [])
    righe = [
        [
            {"text": "📊 Stato", "callback_data": "cb:stato"},
        ],
    ]
    if coda_n > 0:
        righe.append([
            {"text": "📤 Coda ({})".format(coda_n), "callback_data": "cb:coda"},
            {"text": "🗑 Svuota coda", "callback_data": "cb:svuotacoda"},
        ])
    return {"inline_keyboard": righe}


def invia_menu(chat_id, s: dict, message_id: int | None = None) -> None:
    testo = _testo_menu(s)
    markup = json.dumps(_markup_menu(s))
    if message_id:
        try:
            tg("editMessageText", chat_id=chat_id, message_id=message_id,
               text=testo, parse_mode="HTML", reply_markup=markup)
            return
        except Exception:
            pass
    tg("sendMessage", chat_id=chat_id, text=testo, parse_mode="HTML", reply_markup=markup)


def _e_admin(chat: dict, user_id, s: dict, msg: dict | None = None) -> bool:
    tipo = (chat or {}).get("type") or ""
    if tipo == "private":
        return True
    if msg:
        sender_chat = msg.get("sender_chat") or {}
        if sender_chat.get("id") and str(sender_chat.get("id")) == str((chat or {}).get("id") or ""):
            return True
    if user_id == 1087968824:  # GroupAnonymousBot (admin anonimo Telegram)
        return True
    cid = str((chat or {}).get("id") or "")
    admins = (s.get("admin") or {}).get(cid)
    if not admins and cid:
        try:
            ris = tg("getChatAdministrators", chat_id=int(cid))
            admins = [
                (m.get("user") or {}).get("id") for m in ris.get("result", [])
                if (m.get("user") or {}).get("id")
            ]
            s.setdefault("admin", {})[cid] = admins
        except Exception:
            return True
    return not admins or user_id in admins


def gestisci_callback(cq: dict, s: dict) -> None:
    dati = cq.get("data") or ""
    msg = cq.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    mid = msg.get("message_id")
    uid = (cq.get("from") or {}).get("id")
    if not chat_id or chat.get("type") != "private" or not dati.startswith("cb:"):
        return
    if not _e_proprietario_privato(uid, s):
        try:
            tg("answerCallbackQuery", callback_query_id=cq.get("id"),
               text="Solo il proprietario autorizzato può usare questo bot.", show_alert="true")
        except Exception:
            pass
        return
    try:
        tg("answerCallbackQuery", callback_query_id=cq.get("id"))
    except Exception:
        pass

    azione = dati[3:]
    if azione == "menu":
        invia_menu(chat_id, s, mid)
    elif azione == "toggle":
        s["attivo"] = not s.get("attivo", True)
        salva(s)
        invia_menu(chat_id, s, mid)
    elif azione == "stato":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/stato"}, s)
    elif azione == "fonti":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/fonti"}, s)
    elif azione == "eliminafonte":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/eliminafonte"}, s)
    elif azione == "destinazione":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/destinazione"}, s)
    elif azione == "coda":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/coda"}, s)
    elif azione == "svuotacoda":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/svuotacoda"}, s)
        invia_menu(chat_id, s, mid)
    elif azione == "qui":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/qui"}, s)
    elif azione == "inoltra":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/inoltra"}, s)
    elif azione == "stopinoltra":
        comandi({"chat": chat, "from": cq.get("from"), "text": "/stopinoltra"}, s)
    elif azione.startswith("addfonte:"):
        target = azione[9:].strip()
        if target:
            if _e_destinazione_inoltro(target, s):
                tg("sendMessage", chat_id=chat_id,
                   text="⚠️ {} è già la destinazione Mio.".format(_etichetta_chat(target, s)))
                return
            _riattiva_fonte(target, s)
            salva(s)
            tg("sendMessage", chat_id=chat_id,
               text="📡 Fonte riattivata: {} ✅".format(_etichetta_chat(target, s)))
    elif azione.startswith("rmfonte:"):
        target = azione[8:].strip()
        if target:
            if _e_destinazione_inoltro(target, s):
                tg("sendMessage", chat_id=chat_id,
                   text="⚠️ {} è la destinazione Mio, non una fonte. Per toglierla usa /stopinoltra {}.".format(_etichetta_chat(target, s), target))
                return
            lbl = _etichetta_chat(target, s)
            _rimuovi_fonte(target, s)
            salva(s)
            testo_f, mk_f = _render_fonti(s)
            if mid and testo_f:
                try:
                    kwargs_edit = {"chat_id": chat_id, "message_id": mid, "text": testo_f}
                    if mk_f:
                        kwargs_edit["reply_markup"] = json.dumps(mk_f)
                    tg("editMessageText", **kwargs_edit)
                except Exception:
                    pass
            tg("sendMessage", chat_id=chat_id,
               text="🗑 Fonte eliminata: {} ✅\n(Non prenderò più video da questo gruppo; per riattivarla scrivi /usafonte {})".format(lbl, target))
    elif azione.startswith("rmdest:"):
        target = azione[7:].strip()
        if target:
            lbl = _etichetta_chat(target, s)
            _rimuovi_destinazione(target, s)
            salva(s)
            testo_d, mk_d = _render_destinazioni(s)
            if mid and testo_d:
                try:
                    kwargs_edit = {"chat_id": chat_id, "message_id": mid, "text": testo_d}
                    if mk_d:
                        kwargs_edit["reply_markup"] = json.dumps(mk_d)
                    tg("editMessageText", **kwargs_edit)
                except Exception:
                    pass
            tg("sendMessage", chat_id=chat_id, text="🗑 Rimossa destinazione: {} ✅".format(lbl))


_SBLOCCO_RIPRESA = 0.0
SBLOCCO_MAX_LOTE = 5  # per giro, senza dormire tra uno sblocco e l'altro
SBLOCCO_PAUSA = 0.25  # spaziatura media rispettata pianificando il giro successivo
_PROSSIMO_SBLOCCO = 0.0


def _esegui_sbanna_tutti(chat: dict, chat_id, s: dict) -> None:
    """Accoda lo sblocco di tutti gli utenti bannati senza bloccare il bot."""
    attivo = s.get("sblocco_tutti")
    if attivo and (attivo.get("coda") or []):
        fatti = int(attivo.get("sbloccati", 0))
        totale = int(attivo.get("totale", len(attivo.get("coda") or [])))
        restano = len(attivo.get("coda") or [])
        tg("sendMessage", chat_id=chat_id,
           text="🔓 Sblocco già in corso: {}/{} utenti completati (ne restano {}). Scrivi /annulla per fermarlo."
                .format(fatti, totale, restano))
        return

    bannati = s.get("bannati") or {}
    if not bannati:
        tg("sendMessage", chat_id=chat_id, text="Nessun utente bloccato da sbannare.")
        return
    is_privata = (chat or {}).get("type") == "private"
    gruppi_noti = [
        int(cid) for cid, info in (s.get("chats") or {}).items()
        if (info or {}).get("tipo") in ("group", "supergroup")
    ]
    candidati = []
    saltati_senza_chat = 0
    for chi, info in list(bannati.items()):
        ban_chat = (info or {}).get("chat")
        if not is_privata:
            if ban_chat is not None and str(ban_chat) != str(chat_id):
                continue
            target_chat = chat_id
        else:
            if ban_chat is not None:
                target_chat = ban_chat
            elif len(gruppi_noti) == 1:
                target_chat = gruppi_noti[0]
            else:
                saltati_senza_chat += 1
                continue
        candidati.append([str(chi), target_chat, int((info or {}).get("video", 0))])

    if not candidati:
        if saltati_senza_chat:
            tg("sendMessage", chat_id=chat_id,
               text="Esegui /sbannatutti direttamente dentro al gruppo (non riesco a risalire alla chat dai vecchi dati).")
        else:
            tg("sendMessage", chat_id=chat_id,
               text="Nessun utente bloccato trovato per questo gruppo.")
        return

    s["sblocco_tutti"] = {
        "notifica_chat": chat_id,
        "coda": candidati,
        "totale": len(candidati),
        "sbloccati": 0,
        "falliti": 0,
        "permesso_mancante": False,
        "saltati_senza_chat": saltati_senza_chat,
    }
    salva(s)
    if len(candidati) <= SBLOCCO_MAX_LOTE:
        processa_sblocco_tutti(s)
    else:
        tg("sendMessage", chat_id=chat_id,
           text="🔓 Sblocco avviato per {} utenti a piccoli blocchi (il bot resta attivo e ti avviso alla fine). Scrivi /annulla per fermarlo."
                .format(len(candidati)))


def _chat_mio_note(s: dict) -> list[int]:
    """Chat 'Mio' note: prima quelle dallo stato (titolo Mio + destinazioni
    inoltro), poi i fallback noti. Dedup, ordine stabile, solo ID negativi."""
    trovate: list[int] = []

    def aggiungi(valore) -> None:
        try:
            cid = int(valore)
        except (TypeError, ValueError):
            return
        if cid < 0 and cid not in trovate:
            trovate.append(cid)

    for cid, info in (s.get("chats") or {}).items():
        if _e_nome_destinazione((info or {}).get("titolo") or ""):
            aggiungi(cid)
    for cid in (s.get("inoltra_a") or []):
        aggiungi(cid)
    for cid in MIO_FALLBACK_IDS:
        aggiungi(cid)
    return trovate


def _descrivi_errore_telegram(e: Exception) -> str:
    """Errore Telegram esatto: codice + descrizione, per dirlo a Francesco."""
    if isinstance(e, urllib.error.HTTPError):
        descrizione = ""
        try:
            corpo = json.loads(e.read() or b"{}")
            descrizione = str(corpo.get("description") or "").strip()
        except Exception:
            pass
        return "errore Telegram {}{}".format(e.code, ": " + descrizione if descrizione else "")
    return "errore: {}".format(e)


def _esegui_sbanna_mi(chat_id, user_id, s: dict) -> None:
    """Sblocca il proprietario stesso dalle chat Mio note.

    Serve quando il proprietario e' stato bannato da Mio (es. dalla regola
    video) ma non risulta in s['bannati']: /sbannatutti non lo tocca.
    Riporta in chat l'esito per ogni chat, con l'errore Telegram esatto.
    """
    righe = ["🔓 Controllo sblocco per te in Mio:"]
    bot_id = _mio_bot().get("id")
    if not bot_id:
        righe.append("❌ Non riesco a identificare il bot (getMe fallita): riprova tra poco.")
        tg("sendMessage", chat_id=chat_id, text="\n".join(righe))
        return
    for mio_id in _chat_mio_note(s):
        info_chat = (s.get("chats") or {}).get(str(mio_id)) or {}
        titolo = (info_chat.get("titolo") or "Mio").strip() or "Mio"
        tipo = (info_chat.get("tipo") or "").strip()
        etichetta = "{} ({})".format(titolo, mio_id) + (" [{}]".format(tipo) if tipo else "")
        # 1) Il bot puo' sbloccare qui?
        try:
            bot_info = tg("getChatMember", chat_id=mio_id, user_id=int(bot_id)).get("result") or {}
        except Exception as e:
            righe.append("❌ {}: non riesco a controllare il bot: {}.".format(
                etichetta, _descrivi_errore_telegram(e)))
            continue
        bot_stato = str(bot_info.get("status") or "")
        bot_puo = bot_stato == "creator" or (
            bot_stato == "administrator" and bool(bot_info.get("can_restrict_members")))
        # 2) Come risulta il proprietario in questa chat?
        utente_stato = ""
        utente_errore = ""
        try:
            utente_info = tg("getChatMember", chat_id=mio_id, user_id=int(user_id)).get("result") or {}
            utente_stato = str(utente_info.get("status") or "")
        except Exception as e:
            utente_errore = _descrivi_errore_telegram(e)
        if utente_stato in ("member", "administrator", "creator"):
            righe.append("✅ {}: risulti già dentro ({}), nessun ban da togliere.".format(
                etichetta, utente_stato))
            continue
        if not bot_puo:
            if bot_stato in ("left", "kicked", ""):
                dettaglio = "il bot non è membro di questa chat (stato: {})".format(bot_stato or "sconosciuto")
            elif bot_stato == "administrator":
                dettaglio = "il bot è amministratore ma senza il permesso di bannare/gestire membri"
            else:
                dettaglio = "il bot non è amministratore (stato: {})".format(bot_stato)
            righe.append("❌ {}: non posso sbloccarti, {}. Serve un amministratore rimasto dentro che ti tolga il ban.".format(
                etichetta, dettaglio))
            continue
        if utente_stato == "left" and not utente_errore:
            righe.append("ℹ️ {}: non risulti bannato (stato: left), puoi rientrare.".format(etichetta))
            continue
        # 3) Bannato (kicked/restricted) o stato non leggibile: prova lo sblocco.
        try:
            tg("unbanChatMember", chat_id=mio_id, user_id=int(user_id), only_if_banned="true")
            righe.append("🔓 {}: sbloccato ✅ Ora puoi rientrare.".format(etichetta))
        except Exception as e:
            righe.append("❌ {}: sblocco fallito: {}.".format(
                etichetta, _descrivi_errore_telegram(e)))
    tg("sendMessage", chat_id=chat_id, text="\n".join(righe))


def processa_sblocco_tutti(s: dict) -> None:
    """Sblocca a blocchi gli utenti in coda rispettando i limiti di Telegram senza fermare getUpdates."""
    global _SBLOCCO_RIPRESA, _PROSSIMO_SBLOCCO
    if time.time() < max(_SBLOCCO_RIPRESA, _PROSSIMO_SBLOCCO):
        return
    job = s.get("sblocco_tutti")
    if not job:
        return
    coda = job.get("coda") or []
    bannati = s.setdefault("bannati", {})
    fatti_giro = 0
    modificato = False

    while coda and fatti_giro < SBLOCCO_MAX_LOTE:
        chi, target_chat, video_prev = coda[0]
        try:
            tg("unbanChatMember", chat_id=target_chat, user_id=int(chi), only_if_banned="true")
            coda.pop(0)
            bannati.pop(str(chi), None)
            if int(video_prev or 0) > 0:
                chiave_prog = "{}:{}".format(target_chat, chi)
                if chiave_prog not in (s.get("video_pregressi") or {}):
                    s.setdefault("video_pregressi", {})[chiave_prog] = {
                        "video": int(video_prev),
                        "il": date.today().isoformat(),
                    }
            job["sbloccati"] = int(job.get("sbloccati", 0)) + 1
            fatti_giro += 1
            modificato = True
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            desc = (corpo.get("description") or "").lower()
            if e.code == 429:
                attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 15)
                _SBLOCCO_RIPRESA = time.time() + max(3, min(attesa + 1, 120))
                print("sbanna tutti: limite Telegram, riprendo tra {} s (restano {})".format(attesa, len(coda)))
                if modificato:
                    salva(s)
                return
            if e.code == 403 or "not enough rights" in desc or "administrator" in desc:
                job["permesso_mancante"] = True
            print("sbanna tutti: salto {} ({}): {}".format(chi, e.code, desc))
            coda.pop(0)
            job["falliti"] = int(job.get("falliti", 0)) + 1
            fatti_giro += 1
            modificato = True
        except (urllib.error.URLError, OSError) as e:
            print("sbanna tutti: rete ballerina per {}: {}".format(chi, e))
            if modificato:
                salva(s)
            return

    if fatti_giro:
        _PROSSIMO_SBLOCCO = time.time() + fatti_giro * SBLOCCO_PAUSA
    if not coda:
        sbloccati = int(job.get("sbloccati", 0))
        falliti = int(job.get("falliti", 0))
        permesso_mancante = bool(job.get("permesso_mancante"))
        saltati_senza_chat = int(job.get("saltati_senza_chat", 0))
        notifica_chat = job.get("notifica_chat")
        s.pop("sblocco_tutti", None)
        salva(s)
        if notifica_chat:
            parti = []
            if sbloccati == 1:
                parti.append("🔓 Sbloccato 1 utente: ora può rientrare nel gruppo ✅")
            elif sbloccati > 1:
                parti.append("🔓 Sbannati tutti: {} utenti sbloccati e pronti a rientrare ✅".format(sbloccati))
            elif permesso_mancante:
                parti.append("Non riesco a sbloccare gli utenti: mi serve il permesso di bannare/gestire membri.")
            else:
                parti.append("Non sono riuscito a sbloccare alcun utente ({} errori).".format(falliti))
            if sbloccati > 0 and falliti > 0:
                note = "permessi mancanti" if permesso_mancante else "errori Telegram"
                parti.append("({} non sbloccati per {})".format(falliti, note))
            if saltati_senza_chat > 0:
                parti.append("({} vecchi ban senza ID gruppo: usa /sbannatutti nel gruppo)".format(saltati_senza_chat))
            try:
                tg("sendMessage", chat_id=notifica_chat, text=" ".join(parti))
            except Exception as e:
                print("sbanna tutti: avviso finale non inviato: {}".format(e))
    elif modificato:
        salva(s)


def _formatta_tempo_rimasto(dati: dict, minuti: int) -> str:
    scadenza = float((dati or {}).get("t") or 0) + int(minuti) * 60 + 30
    rimasti = int(scadenza - time.time())
    if rimasti <= 0:
        return "scaduto (in controllo)"
    m, sec = divmod(rimasti, 60)
    if m and sec:
        return "{} min {} s".format(m, sec)
    if m:
        return "{} min".format(m)
    return "{} s".format(sec)


def _risolvi_target_utente(testo: str, msg: dict, s: dict) -> tuple[int | None, str, dict | None]:
    for ent in msg.get("entities") or []:
        if ent.get("type") == "text_mention" and (ent.get("user") or {}).get("id"):
            u = ent["user"]
            return int(u["id"]), (u.get("username") or "").lower(), u

    pezzi = testo.split(None, 1)
    if len(pezzi) > 1:
        arg = pezzi[1].strip()
        solo = arg.split()[0].lstrip("@").lower()
        in_attesa = s.get("in_attesa") or {}
        nomi = s.get("nomi") or {}
        if solo.isdigit():
            uid = int(solo)
            u = (in_attesa.get(str(uid)) or {}).get("u")
            label = ((u or {}).get("username") or nomi.get(str(uid)) or "").lower()
            return uid, label, u
        if solo:
            for k, v in nomi.items():
                if v == solo:
                    uid = int(k)
                    u = (in_attesa.get(str(uid)) or {}).get("u")
                    return uid, solo, u
            arg_low = arg.lower()
            for k, dati in in_attesa.items():
                u = (dati or {}).get("u") or {}
                if (u.get("username") or "").lower() == solo or (u.get("first_name") or "").lower() == arg_low:
                    return int(k), (u.get("username") or arg_low).lower(), u
            return None, arg, None

    risposta = msg.get("reply_to_message") or {}
    u_rep = risposta.get("from") or {}
    uid = u_rep.get("id")
    if uid and uid != 1087968824:
        if u_rep.get("username"):
            s.setdefault("nomi", {})[str(uid)] = u_rep["username"].lower()
        return int(uid), (u_rep.get("username") or "").lower(), u_rep
    return None, "", None


def _esegui_mancano(testo: str, msg: dict, chat: dict, chat_id, s: dict) -> None:
    uid, label_cercata, u_nota = _risolvi_target_utente(testo, msg, s)
    if uid is None and label_cercata:
        tg("sendMessage", chat_id=chat_id,
           text="Non trovo nessun utente chiamato «{}» in memoria. Rispondi a un suo messaggio con /mancano oppure scrivi /mancano id.".format(label_cercata))
        return

    is_privata = (chat or {}).get("type") == "private"
    regola = s.get("regola") or {"video": 10, "minuti": 10}
    obiettivo = int(regola.get("video", 10))
    minuti = int(regola.get("minuti", 10))
    in_attesa = s.get("in_attesa") or {}

    if uid is None:
        caller_id = str((msg.get("from") or {}).get("id") or "")
        if caller_id and caller_id in in_attesa:
            dati_c = in_attesa[caller_id]
            if is_privata or dati_c.get("chat") in (None, chat_id):
                uid = int(caller_id)
                u_nota = msg.get("from") or dati_c.get("u")

    if uid is not None:
        chi = str(uid)
        dati = in_attesa.get(chi)
        nomi = s.get("nomi") or {}
        u_disp = dict(u_nota or (dati or {}).get("u") or {})
        if not u_disp.get("id"):
            u_disp["id"] = uid
        if not u_disp.get("username") and nomi.get(chi):
            u_disp["username"] = nomi[chi]
        if not u_disp.get("first_name") and not u_disp.get("username"):
            u_disp["first_name"] = "Utente {}".format(uid)
        tag = menzione(u_disp)

        if dati and (is_privata or dati.get("chat") in (None, chat_id)):
            inviati = int(dati.get("video", 0))
            mancano = max(0, obiettivo - inviati)
            tempo_str = _formatta_tempo_rimasto(dati, minuti)
            if mancano == 0:
                msg_txt = "✅ {} ha inviato tutti i <b>{}/{}</b> video richiesti!".format(tag, inviati, obiettivo)
            elif mancano == 1:
                msg_txt = "⏳ {}: inviati <b>{}/{}</b> video — manca ancora <b>1</b> video (⏱ <b>{}</b>).".format(
                    tag, inviati, obiettivo, tempo_str)
            else:
                msg_txt = "⏳ {}: inviati <b>{}/{}</b> video — ne mancano <b>{}</b> (⏱ <b>{}</b>).".format(
                    tag, inviati, obiettivo, mancano, tempo_str)
            tg("sendMessage", chat_id=chat_id, text=msg_txt, parse_mode="HTML")
            return

        if chi in (s.get("esclusi") or {}):
            tg("sendMessage", chat_id=chat_id,
               text="🛡 {} è escluso dal conteggio video (non deve inviare video).".format(tag),
               parse_mode="HTML")
            return

        ban = (s.get("bannati") or {}).get(chi)
        if ban and (is_privata or ban.get("chat") in (None, chat_id)):
            inviati = int(ban.get("video", 0))
            mancano = max(0, obiettivo - inviati)
            tg("sendMessage", chat_id=chat_id,
               text="🚫 {} risulta bloccato dal {}: aveva inviato <b>{}/{}</b> video (gliene mancavano <b>{}</b>). Usa /riammetti {} per sbloccarlo.".format(
                   tag, ban.get("il", "?"), inviati, obiettivo, mancano, uid),
               parse_mode="HTML")
            return

        pregressi = s.get("video_pregressi") or {}
        vp = None
        if not is_privata:
            vp = pregressi.get("{}:{}".format(chat_id, chi))
        else:
            for pk, pv in pregressi.items():
                if pk.endswith(":" + chi):
                    vp = pv
                    break
        if vp and int(vp.get("video", 0)) > 0:
            inviati = int(vp["video"])
            mancano = max(0, obiettivo - inviati)
            tg("sendMessage", chat_id=chat_id,
               text="ℹ️ {} aveva inviato <b>{}/{}</b> video in precedenza: se rientra gliene mancheranno <b>{}</b>.".format(
                   tag, inviati, obiettivo, mancano),
               parse_mode="HTML")
            return

        tg("sendMessage", chat_id=chat_id,
           text="✅ {} non è in attesa (ha già completato i {} video richiesti o non ha obblighi attivi).".format(tag, obiettivo),
           parse_mode="HTML")
        return

    voci = [
        (chi, d) for chi, d in in_attesa.items()
        if is_privata or (d or {}).get("chat") in (None, chat_id)
    ]
    if not voci:
        tg("sendMessage", chat_id=chat_id,
           text="Nessun utente è attualmente in attesa di inviare video ✅\nPer controllare un utente preciso: rispondi a un suo messaggio con /mancano oppure scrivi /mancano @nome o /mancano id.")
        return

    voci.sort(key=lambda kv: float((kv[1] or {}).get("t") or 0))
    nomi = s.get("nomi") or {}
    righe = []
    for chi, d in voci[:30]:
        u_disp = dict((d or {}).get("u") or {})
        if not u_disp.get("id"):
            u_disp["id"] = chi
        if not u_disp.get("username") and nomi.get(chi):
            u_disp["username"] = nomi[chi]
        if not u_disp.get("first_name") and not u_disp.get("username"):
            u_disp["first_name"] = "Utente {}".format(chi)
        inviati = int((d or {}).get("video", 0))
        mancano = max(0, obiettivo - inviati)
        tempo_str = _formatta_tempo_rimasto(d, minuti)
        righe.append("• {} (<code>{}</code>): <b>{}/{}</b> — mancano <b>{}</b> · ⏱ {}".format(
            menzione(u_disp), chi, inviati, obiettivo, mancano, tempo_str))

    coda_extra = "\n<i>...e altri {} utenti</i>".format(len(voci) - 30) if len(voci) > 30 else ""
    testo_risp = "⏳ <b>Utenti in attesa ({}):</b>\n{}\n{}\nRegola attuale: {} video (timer {} min).".format(
        len(voci), "\n".join(righe), coda_extra, obiettivo, minuti)
    tg("sendMessage", chat_id=chat_id, text=testo_risp, parse_mode="HTML")


def _rispondi(chat_id, is_privata: bool, testo: str, **extra) -> None:
    campi = {"chat_id": chat_id, "text": testo}
    campi.update(extra)
    if is_privata and "reply_markup" not in campi:
        campi["reply_markup"] = json.dumps(tastiera_privata())
    tg("sendMessage", **campi)


def comandi(msg: dict, s: dict) -> None:
    testo = (msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    is_privata = chat.get("type") == "private"
    caller_id = (msg.get("from") or {}).get("id") or chat_id
    cmd_rapido = testo.split()[0].split("@")[0].lower() if testo.startswith("/") else ""
    if cmd_rapido in ("/sbannami", "/sbloccami"):
        # Solo in privato e solo per il proprietario noto: sblocca se stesso
        # da Mio anche se non risulta tra i bannati del bot. Mai utenti normali.
        if not is_privata or not _e_proprietario_privato(caller_id, s):
            return
        _esegui_sbanna_mi(chat_id, caller_id, s)
        return
    if cmd_rapido in ("/sbannatutti", "/sbloccatutti", "/sbanna", "/annulla"):
        # Solo proprietari/gestori: mai utenti normali (in privato vale la
        # cache proprietari, cosi' chi e' stato bannato dal gruppo puo'
        # comunque sbloccarsi da qui).
        if not _e_gestore_comando(chat, caller_id, s, msg):
            return
        if cmd_rapido == "/annulla":
            if s.get("sblocco_tutti"):
                s.pop("sblocco_tutti", None)
                salva(s)
                tg("sendMessage", chat_id=chat_id, text="🔓 Sblocco fermato ✅")
            return
        _esegui_sbanna_tutti(chat, chat_id, s)
        return
    if not is_privata:
        return
    e_owner = _e_proprietario_privato(caller_id, s)
    low = testo.lower()

    if e_owner and not testo.startswith("/"):
        if "menu" in low:
            testo = "/menu"
        elif low.endswith("stato"):
            testo = "/stato"
        elif "elimina fonte" in low or "eliminafonte" in low:
            testo = "/eliminafonte"
        elif "fonti" in low or "gruppi fonte" in low:
            testo = "/fonti"
        elif "destinazione" in low:
            testo = "/destinazione"
        elif "coda inoltri" in low or low == "coda":
            testo = "/coda"
        elif "attiva / disattiva" in low:
            testo = "/disattiva" if s.get("attivo", True) else "/attiva"
        elif low.endswith("aiuto"):
            testo = "/aiuto"

    if not testo.startswith("/"):
        return
    cmd = testo.split()[0].split("@")[0].lower()
    if cmd == "/start":
        campi_start = {
            "chat_id": chat_id,
            "text": "Ciao, inviami i video che ricambio.",
        }
        if e_owner:
            registra_comandi(s)
            campi_start["reply_markup"] = json.dumps(tastiera_privata())
        else:
            campi_start["reply_markup"] = json.dumps({"remove_keyboard": True})
        tg("sendMessage", **campi_start)
        return
    if not e_owner:
        return
    if cmd == "/menu":
        tg("sendMessage", chat_id=chat_id, text="Tastiera aggiornata 👇",
           reply_markup=json.dumps(tastiera_privata()))
        invia_menu(chat_id, s)
        return
    if cmd in ("/aiuto", "/help"):
        registra_comandi(s)
        tg(
            "sendMessage",
            chat_id=chat_id,
            text=("<b>Scambio Video 1:1 (Mio)</b>\n"
                  "• Chiunque può usare /start e inviare video in privato: il bot ricambia 1:1 da <b>Mio</b> senza ripetizioni e inoltra su <b>Mio</b> solo i video nuovi.\n\n"
                  "<b>Comandi principali:</b>\n"
                  "/menu — pannello rapido\n"
                  "/stato — memoria video, pronti in Mio e scambi\n"
                  "/sbannatutti — sblocca tutti gli utenti bannati dal bot (anche in gruppo)\n"
                  "/sbannami — sblocca te stesso da Mio se sei stato bannato (solo proprietario)"),
            parse_mode="HTML",
            reply_markup=json.dumps(tastiera_privata()),
        )
    elif cmd == "/stato":
        _sincronizza_destinazione_mio(s)
        dests = list(s.get("inoltra_a") or [])
        dest_str = ", ".join(_etichetta_chat(d, s) for d in dests) if dests else "nessuna (usa /destinazione ID)"
        coda_n = len(s.get("coda_inoltro") or [])
        arch_n = sum(1 for v in (s.get("archivio_mio") or []) if _e_destinazione_inoltro(v.get("c"), s))
        scambi_tot = sum(int((v or {}).get("tot") or 0) for v in (s.get("scambi_inviati") or {}).values())
        scambi_att = sum(int(v or 0) for v in (s.get("scambi_attesa") or {}).values())
        _rispondi(
            chat_id, True,
            "Video in memoria: {} (archivio permanente ✅)\n"
            "Attivo: {}\n"
            "Video pronti in Mio per scambi: {}\n"
            "Scambi inviati: {} (in attesa: {})\n"
            "In coda verso Mio: {}\n"
            "Destinazione: {}".format(
                len(s.get("visti") or {}), "sì ✅" if s["attivo"] else "no ⏸",
                arch_n, scambi_tot, scambi_att,
                coda_n, dest_str),
        )
    elif cmd == "/fonti":
        _sincronizza_destinazione_mio(s)
        testo_f, mk_f = _render_fonti(s)
        if mk_f:
            tg("sendMessage", chat_id=chat_id, text=testo_f, reply_markup=json.dumps(mk_f))
        else:
            _rispondi(chat_id, True, testo_f)
    elif cmd in ("/eliminafonte", "/rimuovifonte", "/stopfonte", "/toglifonte", "/delfonte"):
        _sincronizza_destinazione_mio(s)
        pezzi = testo.split(None, 1)
        arg = pezzi[1].strip() if len(pezzi) > 1 else ""
        if arg:
            if arg.lstrip("-").isdigit():
                tid = arg
                if _e_destinazione_inoltro(tid, s):
                    _rispondi(
                        chat_id, True,
                        "⚠️ {} è la destinazione Mio, non una fonte. Per toglierla usa /stopinoltra {}.".format(_etichetta_chat(tid, s), tid),
                    )
                    return
                lbl = _etichetta_chat(tid, s)
                _rimuovi_fonte(tid, s)
                salva(s)
                _rispondi(
                    chat_id, True,
                    "🗑 Fonte eliminata: {} ✅\n(Non prenderò più video da questo gruppo; per riattivarla scrivi /usafonte {})".format(lbl, tid),
                )
                return
            arg_low = arg.lower()
            attive = _fonti_attive(s)
            match_esatti = [(cid, info) for cid, info in attive if ((info or {}).get("titolo") or "").strip().lower() == arg_low]
            matches = match_esatti or [
                (cid, info) for cid, info in attive
                if arg_low in ((info or {}).get("titolo") or "").strip().lower()
            ]
            if len(matches) == 1:
                tid = matches[0][0]
                lbl = _etichetta_chat(tid, s)
                _rimuovi_fonte(tid, s)
                salva(s)
                _rispondi(
                    chat_id, True,
                    "🗑 Fonte eliminata: {} ✅\n(Non prenderò più video da questo gruppo; per riattivarla scrivi /usafonte {})".format(lbl, tid),
                )
                return
            if len(matches) > 1:
                testo_m, mk_m = _render_fonti(s, sottoinsieme=matches, intestazione="Ho trovato più fonti con «{}». Scegli quale eliminare:".format(arg))
                tg("sendMessage", chat_id=chat_id, text=testo_m, reply_markup=json.dumps(mk_m))
                return
            testo_f, mk_f = _render_fonti(s, intestazione="Non trovo nessuna fonte chiamata «{}».".format(arg))
            if mk_f:
                tg("sendMessage", chat_id=chat_id, text=testo_f, reply_markup=json.dumps(mk_f))
            else:
                _rispondi(chat_id, True, testo_f)
            return
        testo_f, mk_f = _render_fonti(s, intestazione="Tocca la fonte che vuoi eliminare (oppure scrivi /eliminafonte ID):")
        if mk_f:
            tg("sendMessage", chat_id=chat_id, text=testo_f, reply_markup=json.dumps(mk_f))
        else:
            _rispondi(chat_id, True, testo_f)
    elif cmd in ("/usafonte", "/riattivafonte", "/aggiungifonte"):
        pezzi = testo.split(None, 1)
        arg = pezzi[1].strip() if len(pezzi) > 1 else ""
        if arg and arg.lstrip("-").isdigit():
            tid = arg
            if _e_destinazione_inoltro(tid, s):
                _rispondi(chat_id, True, "⚠️ {} è già la destinazione Mio.".format(_etichetta_chat(tid, s)))
                return
            _riattiva_fonte(tid, s)
            salva(s)
            _rispondi(chat_id, True, "📡 Fonte riattivata: {} ✅".format(_etichetta_chat(tid, s)))
        else:
            escl = [str(x) for x in (s.get("fonti_escluse") or []) if not _e_destinazione_inoltro(x, s)]
            if escl:
                bottoni = [[{"text": "📡 Riattiva {}".format(_etichetta_chat(fid, s)), "callback_data": "cb:addfonte:{}".format(fid)}] for fid in escl[:25]]
                tg("sendMessage", chat_id=chat_id,
                   text="Fonti eliminate ({}):\nTocca quale vuoi riattivare (oppure scrivi /usafonte ID):".format(len(escl)),
                   reply_markup=json.dumps({"inline_keyboard": bottoni}))
            else:
                _rispondi(chat_id, True, "Nessuna fonte eliminata al momento. Per riattivarne una specifica scrivi /usafonte ID.")
    elif cmd in ("/destinazione", "/mio", "/inoltra"):
        pezzi = testo.split(None, 1)
        arg = pezzi[1].strip() if len(pezzi) > 1 else ""
        if arg and arg.lstrip("-").isdigit():
            try:
                tid = int(arg)
            except ValueError:
                tid = arg
            s["inoltra_esclusi"] = [x for x in (s.get("inoltra_esclusi") or []) if str(x) != str(tid)]
            s["fonti_escluse"] = [x for x in (s.get("fonti_escluse") or []) if str(x) != str(tid)]
            if all(str(x) != str(tid) for x in s["inoltra_a"]):
                s["inoltra_a"].append(tid)
            if str(tid) not in (s.get("chats") or {}):
                try:
                    rc = tg("getChat", chat_id=int(tid))
                    cr = rc.get("result") or {}
                    s.setdefault("chats", {})[str(tid)] = {
                        "titolo": cr.get("title") or cr.get("first_name") or "",
                        "tipo": cr.get("type") or ("supergroup" if str(tid).startswith("-100") else "group"),
                    }
                except Exception:
                    pass
            salva(s)
            _rispondi(chat_id, True, "🎯 Destinazione aggiunta: {} ✅".format(_etichetta_chat(tid, s)))
            return
        _sincronizza_destinazione_mio(s)
        testo_d, mk_d = _render_destinazioni(s)
        if mk_d:
            tg("sendMessage", chat_id=chat_id, text=testo_d, reply_markup=json.dumps(mk_d))
        else:
            _rispondi(chat_id, True, testo_d)
    elif cmd in ("/coda", "/inarrivo"):
        coda = s.get("coda_inoltro") or []
        if not coda:
            _rispondi(chat_id, True, "📤 La coda inoltri è vuota: tutti i video nuovi sono già stati inviati ✅")
        else:
            per_dest: dict[str, int] = {}
            for voce in coda:
                dk = str(voce.get("d"))
                per_dest[dk] = per_dest.get(dk, 0) + 1
            dettaglio = "\n".join("• {}: {} video".format(_etichetta_chat(d, s), n) for d, n in per_dest.items())
            _rispondi(
                chat_id, True,
                "📤 Video in coda da inviare: {}\n{}\n\nScrivi /svuotacoda se vuoi annullare gli invii in sospeso."
                .format(len(coda), dettaglio),
            )
    elif cmd == "/svuotacoda":
        n = len(s.get("coda_inoltro") or [])
        s["coda_inoltro"] = []
        salva(s)
        _rispondi(
            chat_id, True,
            "🗑 Coda svuotata ({} invii annullati; i video restano comunque salvati in memoria).".format(n)
            if n else "La coda inoltri era già vuota ✅",
        )
    elif cmd in ("/qui", "/chat"):
        me = _mio_bot(forza=True)
        mio = me.get("id")
        priv = me.get("can_read_all_group_messages")
        riga_priv = "spenta ✅" if priv is True else ("ATTIVA ⚠️ (disattiva Group Privacy su @BotFather)" if priv is False else "non verificata")
        pezzi = testo.split(None, 1)
        arg = pezzi[1].strip() if len(pezzi) > 1 else ""
        if arg and arg.lstrip("-").isdigit():
            tid = arg
            titolo = ""
            stato = ""
            mod = "FONTE solo ascolto e inoltro"
            try:
                info = tg("getChat", chat_id=int(tid))
                cr = info.get("result") or {}
                titolo = cr.get("title") or cr.get("first_name") or ""
                if titolo and not _e_fonte_esclusa(tid, s):
                    s.setdefault("chats", {})[str(tid)] = {"titolo": titolo, "tipo": cr.get("type") or "supergroup"}
            except Exception as e:
                titolo = "(non letta: {})".format(e)
            if mio:
                try:
                    membro = tg("getChatMember", chat_id=int(tid), user_id=mio)
                    r = membro.get("result") or {}
                    if not _e_fonte_esclusa(tid, s):
                        _aggiorna_ruolo_chat(tid, s, r)
                    stato = r.get("status") or ""
                except urllib.error.HTTPError as e:
                    stato = "errore permessi ({})".format(e.code)
            if _e_destinazione_inoltro(tid, s):
                mod = "DESTINAZIONE (Mio)"
            elif _e_fonte_esclusa(tid, s):
                mod = "FONTE ELIMINATA (usa /usafonte {})".format(tid)
            elif _bot_e_moderatore(tid, s):
                mod = "FONTE + anti-doppioni (admin)"
            _rispondi(
                chat_id, True,
                "Chat: {}\nTitolo: {}\nIo sono: {}\nModalità: {}\nPrivacy Mode (@BotFather): {}".format(
                    tid, titolo, stato or "?", mod, riga_priv),
            )
            return
        righe = ["🔍 Verifica bot e gruppi:", "Privacy Mode (@BotFather): {}".format(riga_priv)]
        for d in list(s.get("inoltra_a") or []):
            st_d = "?"
            if mio:
                try:
                    r = (tg("getChatMember", chat_id=int(d), user_id=mio).get("result") or {})
                    st_d = r.get("status") or "?"
                except Exception:
                    st_d = "non raggiungibile ⚠️"
            righe.append("🎯 Destinazione {}: io sono «{}»".format(_etichetta_chat(d, s), st_d))
        fonti = _fonti_attive(s)
        righe.append("📡 Fonti attive: {}".format(len(fonti)))
        for cid, _cinfo in fonti[:15]:
            st_f = ((s.get("bot_ruolo") or {}).get(str(cid)) or {}).get("stato") or "member"
            righe.append("• {}: {}".format(_etichetta_chat(cid, s), st_f))
        if len(fonti) > 15:
            righe.append("...e altri {} gruppi (usa /qui ID per controllarne uno preciso).".format(len(fonti) - 15))
        _rispondi(chat_id, True, "\n".join(righe))
    elif cmd in ("/stopinoltra", "/noninoltrare"):
        pezzi = testo.split()
        if len(pezzi) > 1 and pezzi[1].lstrip("-").isdigit():
            target_id = pezzi[1].strip()
            lbl = _etichetta_chat(target_id, s)
            _rimuovi_destinazione(target_id, s)
            salva(s)
            _rispondi(chat_id, True, "Va bene, non ti copio più niente su {} ✅".format(lbl))
        else:
            testo_d, mk_d = _render_destinazioni(s)
            if mk_d:
                tg("sendMessage", chat_id=chat_id, text=testo_d, reply_markup=json.dumps(mk_d))
            else:
                _rispondi(chat_id, True, testo_d)
    elif cmd in ("/soloinoltro", "/soloascolto"):
        pezzi = testo.split(None, 1)
        arg = pezzi[1].strip() if len(pezzi) > 1 else ""
        if not arg or not arg.lstrip("-").isdigit():
            _rispondi(chat_id, True, "Scrivi /soloinoltro ID (es. /soloinoltro -1001234567890) per attivare o disattivare la modalità silenziosa su quel gruppo.")
            return
        lista_solo = s.setdefault("solo_inoltro", [])
        cid_s = arg
        lbl = _etichetta_chat(cid_s, s)
        if any(str(x) == cid_s for x in lista_solo):
            s["solo_inoltro"] = [x for x in lista_solo if str(x) != cid_s]
            salva(s)
            _rispondi(chat_id, True, "Modalità automatica ripristinata per {}.".format(lbl))
        else:
            lista_solo.append(cid_s)
            salva(s)
            _rispondi(chat_id, True, "Modalità solo ascolto e inoltro attiva per {} ✅".format(lbl))
    elif cmd in ("/attiva", "/disattiva"):
        s["attivo"] = cmd == "/attiva"
        salva(s)
        _rispondi(chat_id, True, "Ora sono " + ("attivo ✅" if s["attivo"] else "spento ⏸"))


_BOT_INFO: dict | None = None


def _mio_bot(forza: bool = False) -> dict:
    global _BOT_INFO
    if _BOT_INFO is not None and not forza:
        return _BOT_INFO
    try:
        ris = tg("getMe")
        if isinstance(ris.get("result"), dict):
            _BOT_INFO = ris["result"]
    except Exception:
        pass
    return _BOT_INFO or {}


def _aggiorna_ruolo_chat(chat_id, s: dict, membro_info: dict | None = None) -> dict | None:
    if not chat_id:
        return None
    if membro_info is None:
        bot_id = _mio_bot().get("id")
        if not bot_id:
            return None
        ris = tg("getChatMember", chat_id=int(chat_id), user_id=bot_id)
        membro_info = ris.get("result") or {}
    st = membro_info.get("status") or ""
    ruolo = {
        "stato": st,
        "cancella": bool(st == "creator" or membro_info.get("can_delete_messages")),
        "banna": bool(st == "creator" or membro_info.get("can_restrict_members")),
    }
    s.setdefault("bot_ruolo", {})[str(chat_id)] = ruolo
    return ruolo


def _bot_e_moderatore(chat_id, s: dict) -> bool:
    if not chat_id:
        return False
    cid = str(chat_id)
    if cid.isdigit():
        return False
    if any(str(x) == cid for x in (s.get("solo_inoltro") or [])):
        return False
    ruolo = (s.get("bot_ruolo") or {}).get(cid)
    if ruolo is None:
        try:
            ruolo = _aggiorna_ruolo_chat(chat_id, s)
        except Exception:
            ruolo = None
    return bool(ruolo and ruolo.get("stato") in ("administrator", "creator") and ruolo.get("cancella"))


def _bot_puo_bannare(chat_id, s: dict) -> bool:
    if not _bot_e_moderatore(chat_id, s):
        return False
    ruolo = (s.get("bot_ruolo") or {}).get(str(chat_id)) or {}
    return bool(ruolo.get("stato") == "creator" or ruolo.get("banna"))


def _proprietari_privati(s: dict) -> set[str]:
    """Restituisce gli ID Telegram autorizzati a comandare il bot in chat privata (admin di Mio / destinazioni)."""
    trusted: set[str] = set()
    bot_id = _mio_bot().get("id")
    env_owners = (os.environ.get("PROPRIETARIO_ID") or os.environ.get("OWNER_ID") or "").strip()
    for part in env_owners.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) > 0:
            trusted.add(part)
    dest_cids: list[str] = []
    for x in (s.get("inoltra_a") or []):
        try:
            xi = int(x)
            if xi > 0:
                trusted.add(str(xi))
            elif xi < 0 and str(xi) not in dest_cids:
                dest_cids.append(str(xi))
        except (TypeError, ValueError):
            pass
    for cid, info in (s.get("chats") or {}).items():
        if _e_nome_destinazione((info or {}).get("titolo") or "") and str(cid) not in dest_cids:
            dest_cids.append(str(cid))
    # Chi era gia' proprietario resta tale anche se non e' piu' admin live
    # della destinazione (es. bannato dal gruppo Mio dalla regola video):
    # senza questo, /sbannatutti in privato non lo riconoscerebbe piu'.
    for uid in (s.get("proprietari") or []):
        if str(uid).isdigit() and int(uid) != bot_id:
            trusted.add(str(uid))
    for cid in dest_cids:
        for uid in ((s.get("admin") or {}).get(cid) or []):
            if uid and uid != bot_id:
                trusted.add(str(uid))
    trovati_live = set()
    for cid in dest_cids:
        admins = (s.get("admin") or {}).get(cid)
        if not admins:
            try:
                ris = tg("getChatAdministrators", chat_id=int(cid))
                admins = [
                    (m.get("user") or {}).get("id") for m in ris.get("result", [])
                    if (m.get("user") or {}).get("id")
                ]
                if admins:
                    s.setdefault("admin", {})[cid] = admins
            except Exception:
                admins = []
        for uid in (admins or []):
            if uid and uid != bot_id:
                trovati_live.add(str(uid))
                trusted.add(str(uid))
    if trusted:
        # La cache proprietari si allarga soltanto, non si restringe mai:
        # un ban o un cambio admin live non deve chiudere fuori il padrone.
        s["proprietari"] = sorted(trusted)
    return trusted


def _e_proprietario_privato(user_id, s: dict) -> bool:
    if not user_id:
        return False
    trusted = _proprietari_privati(s)
    return bool(trusted and str(user_id) in trusted)


def _proprietari_noti(s: dict) -> set[str]:
    trusted = _proprietari_privati(s)
    bot_id = _mio_bot().get("id")
    for cid, ruolo in (s.get("bot_ruolo") or {}).items():
        if (ruolo or {}).get("stato") in ("administrator", "creator"):
            for uid in ((s.get("admin") or {}).get(str(cid)) or []):
                if uid and uid != bot_id:
                    trusted.add(str(uid))
    return trusted


def _e_gestore_comando(chat: dict, user_id, s: dict, msg: dict | None = None) -> bool:
    """True solo per proprietari noti o admin veri del gruppo (mai utenti normali)."""
    if (chat or {}).get("type") == "private":
        return _e_proprietario_privato(user_id, s)
    chat_id = (chat or {}).get("id")
    if msg:
        sender_chat = msg.get("sender_chat") or {}
        if sender_chat.get("id") and str(sender_chat.get("id")) == str(chat_id or ""):
            return True  # admin anonimo del gruppo (garantito da Telegram)
    if user_id == 1087968824:  # GroupAnonymousBot
        return True
    if not user_id:
        return False
    if str(user_id) in _proprietari_noti(s):
        return True
    admins = (s.get("admin") or {}).get(str(chat_id))
    if admins is None and chat_id:
        try:
            ris = tg("getChatAdministrators", chat_id=int(chat_id))
            admins = [
                (m.get("user") or {}).get("id") for m in ris.get("result", [])
                if (m.get("user") or {}).get("id")
            ]
            s.setdefault("admin", {})[str(chat_id)] = admins
        except Exception:
            return False
    return bool(admins) and user_id in admins


def _e_nome_destinazione(titolo: str) -> bool:
    return (titolo or "").strip().lower() == "mio"


def _etichetta_chat(chat_id, s: dict) -> str:
    info = (s.get("chats") or {}).get(str(chat_id)) or {}
    titolo = (info.get("titolo") or "").strip()
    return "{} ({})".format(titolo, chat_id) if titolo else str(chat_id)


def _e_destinazione_inoltro(chat_id, s: dict) -> bool:
    if not chat_id:
        return False
    cid = str(chat_id)
    return any(str(x) == cid for x in (s.get("inoltra_a") or []))


def _assicura_mio_destinazione(chat_id, titolo: str, s: dict) -> bool:
    if not chat_id or not _e_nome_destinazione(titolo):
        return False
    cid = str(chat_id)
    if cid.isdigit():
        return False
    if any(str(x) == cid for x in (s.get("inoltra_esclusi") or [])):
        return False
    dest = s.setdefault("inoltra_a", [])
    if any(str(x) == cid for x in dest):
        return False
    for esistente in dest:
        info_es = (s.get("chats") or {}).get(str(esistente)) or {}
        if _e_nome_destinazione(info_es.get("titolo") or ""):
            return False
    try:
        dest.append(int(chat_id))
    except (TypeError, ValueError):
        dest.append(chat_id)
    print("destinazione automatica rilevata: {} ({})".format(titolo, chat_id))
    return True


def _sincronizza_destinazione_mio(s: dict) -> bool:
    cambiato = False
    for cid, info in list((s.get("chats") or {}).items()):
        if (info or {}).get("tipo") in ("group", "supergroup", "channel"):
            if _assicura_mio_destinazione(cid, (info or {}).get("titolo") or "", s):
                cambiato = True
    return cambiato


def _gestisci_mio_ruolo(mcm: dict, s: dict) -> None:
    chat = (mcm or {}).get("chat") or {}
    chat_id = chat.get("id")
    titolo = chat.get("title") or chat.get("first_name") or ""
    if not chat_id or chat.get("type") not in ("group", "supergroup", "channel"):
        return
    if chat.get("type") == "channel" and not (_e_destinazione_inoltro(chat_id, s) or _e_nome_destinazione(titolo)):
        return
    old_st = ((mcm.get("old_chat_member") or {}).get("status") or "")
    ncm = mcm.get("new_chat_member") or {}
    new_st = ncm.get("status") or ""
    if new_st in ("left", "kicked"):
        (s.get("bot_ruolo") or {}).pop(str(chat_id), None)
        (s.get("admin") or {}).pop(str(chat_id), None)
        if not _e_destinazione_inoltro(chat_id, s):
            (s.get("chats") or {}).pop(str(chat_id), None)
            s["coda_inoltro"] = [v for v in (s.get("coda_inoltro") or []) if str(v.get("f")) != str(chat_id)]
        print("rimosso dal gruppo {} ({})".format(chat_id, titolo))
        return
    if old_st in ("left", "kicked", ""):
        s["fonti_escluse"] = [x for x in (s.get("fonti_escluse") or []) if str(x) != str(chat_id)]
    if _e_fonte_esclusa(chat_id, s):
        return
    s.setdefault("chats", {})[str(chat_id)] = {
        "titolo": titolo,
        "tipo": chat.get("type"),
    }
    _assicura_mio_destinazione(chat_id, titolo, s)
    ruolo = _aggiorna_ruolo_chat(chat_id, s, ncm)
    if old_st in ("left", "kicked", "") and new_st not in ("administrator", "creator"):
        me = _mio_bot(forza=True)
        if me.get("can_read_all_group_messages") is False and not _e_destinazione_inoltro(chat_id, s):
            print("ATTENZIONE: aggiunto in {} come membro normale ma Privacy Mode e' attiva su @BotFather!".format(chat_id))
    print("ruolo aggiornato in {}: {}".format(chat_id, ruolo))


def _tipo_chat_etichetta(chat_id, s: dict) -> str:
    cid = str(chat_id)
    info = (s.get("chats") or {}).get(cid) or {}
    tipo = info.get("tipo") or ""
    if tipo == "private" or cid.isdigit():
        return "chat privata"
    if tipo == "supergroup" or cid.startswith("-100"):
        return "supergruppo"
    return "gruppo normale"


def _e_fonte_esclusa(chat_id, s: dict) -> bool:
    if not chat_id or _e_destinazione_inoltro(chat_id, s):
        return False
    cid = str(chat_id)
    return any(str(x) == cid for x in (s.get("fonti_escluse") or []))


def _fonti_attive(s: dict) -> list[tuple[str, dict]]:
    out = []
    for cid, cinfo in (s.get("chats") or {}).items():
        if (cinfo or {}).get("tipo") not in ("group", "supergroup"):
            continue
        if _e_destinazione_inoltro(cid, s) or _e_fonte_esclusa(cid, s):
            continue
        out.append((cid, cinfo or {}))
    return out


def _rimuovi_fonte(target_id, s: dict) -> None:
    tid = str(target_id)
    if _e_destinazione_inoltro(tid, s):
        return
    (s.get("chats") or {}).pop(tid, None)
    (s.get("bot_ruolo") or {}).pop(tid, None)
    (s.get("admin") or {}).pop(tid, None)
    s["solo_inoltro"] = [x for x in (s.get("solo_inoltro") or []) if str(x) != tid]
    s["coda_inoltro"] = [v for v in (s.get("coda_inoltro") or []) if str(v.get("f")) != tid]
    escl = s.setdefault("fonti_escluse", [])
    if tid not in [str(x) for x in escl]:
        escl.append(tid)


def _riattiva_fonte(target_id, s: dict, chat: dict | None = None) -> None:
    tid = str(target_id)
    s["fonti_escluse"] = [x for x in (s.get("fonti_escluse") or []) if str(x) != tid]
    if chat and chat.get("type") in ("group", "supergroup"):
        s.setdefault("chats", {})[tid] = {
            "titolo": chat.get("title") or chat.get("first_name") or "",
            "tipo": chat.get("type"),
        }
    elif tid not in (s.get("chats") or {}):
        tipo = "supergroup" if tid.startswith("-100") else "group"
        titolo = ""
        try:
            rc = tg("getChat", chat_id=int(tid))
            cr = rc.get("result") or {}
            titolo = cr.get("title") or ""
            tipo = cr.get("type") or tipo
        except Exception:
            pass
        s.setdefault("chats", {})[tid] = {"titolo": titolo, "tipo": tipo}


def _render_fonti(
    s: dict,
    sottoinsieme: list[tuple[str, dict]] | None = None,
    intestazione: str | None = None,
) -> tuple[str, dict | None]:
    attive = sottoinsieme if sottoinsieme is not None else _fonti_attive(s)
    if not attive:
        return (
            "Nessun gruppo fonte collegato finora.\n"
            "Aggiungimi come membro normale in qualsiasi gruppo da cui vuoi prendere i video (con Group Privacy spenta su @BotFather) e inizierò a controllare i video in arrivo.",
            None,
        )
    me = _mio_bot()
    privacy_off = me.get("can_read_all_group_messages")
    righe = []
    bottoni = []
    ha_normale = False
    for cid, _cinfo in attive:
        e_mod = _bot_e_moderatore(cid, s)
        if not e_mod:
            ha_normale = True
        lbl = _etichetta_chat(cid, s)
        righe.append("• {} — {}".format(
            lbl,
            "admin (solo-inoltro con /soloinoltro)" if e_mod else "membro normale (silenzioso)",
        ))
        if len(bottoni) < 25:
            bottoni.append([{"text": "🗑 Elimina {}".format(lbl[:40]), "callback_data": "cb:rmfonte:{}".format(cid)}])
    extra_priv = ""
    if ha_normale and privacy_off is False:
        extra_priv = "\n\n⚠️ Privacy Mode è ancora attiva su @BotFather: imposta Group Privacy → Turn off e riaggiungimi nei gruppi fonte."
    titolo = intestazione or "📡 Gruppi fonte ({}):".format(len(attive))
    testo = "{}\n{}{}".format(titolo, "\n".join(righe[:30]), extra_priv)
    if len(attive) > 30:
        testo += "\n...e altri {} gruppi. Per quelli non in bottone usa /eliminafonte ID.".format(len(attive) - 30)
    else:
        testo += "\n\nTocca un bottone qui sotto se vuoi eliminare una fonte (oppure scrivi /eliminafonte ID):"
    return testo, {"inline_keyboard": bottoni}


def _rimuovi_destinazione(target_id, s: dict) -> None:
    tid = str(target_id)
    s["inoltra_a"] = [x for x in (s.get("inoltra_a") or []) if str(x) != tid]
    s["coda_inoltro"] = [v for v in (s.get("coda_inoltro") or []) if str(v.get("d")) != tid]
    s["archivio_mio"] = [v for v in (s.get("archivio_mio") or []) if str(v.get("c")) != tid]
    titolo_chat = ((s.get("chats") or {}).get(tid) or {}).get("titolo") or ""
    if _e_nome_destinazione(titolo_chat):
        escl = s.setdefault("inoltra_esclusi", [])
        if tid not in [str(x) for x in escl]:
            escl.append(tid)


def _render_destinazioni(s: dict) -> tuple[str, dict | None]:
    dests = list(s.get("inoltra_a") or [])
    if not dests:
        return (
            "Nessuna destinazione configurata.\n"
            "Aggiungimi nel gruppo chiamato Mio (oppure scrivi qui /destinazione ID).",
            None,
        )
    righe = ["• {} [{}]".format(_etichetta_chat(d, s), _tipo_chat_etichetta(d, s)) for d in dests]
    bottoni = [[{"text": "🗑 Togli {}".format(_etichetta_chat(d, s)), "callback_data": "cb:rmdest:{}".format(d)}] for d in dests]
    testo = (
        "🎯 Destinazione attiva ({}):\n{}\n\n"
        "Tutti gli altri gruppi in cui mi aggiungi vengono usati come fonti.\n"
        "Tocca un bottone qui sotto se vuoi togliere una chat in più:"
    ).format(len(dests), "\n".join(righe))
    return testo, {"inline_keyboard": bottoni}


def _migra_chat_supergruppo(vecchio_id, nuovo_id, s: dict) -> None:
    if not vecchio_id or not nuovo_id or str(vecchio_id) == str(nuovo_id):
        return
    vid, nid = str(vecchio_id), int(nuovo_id)
    nids = str(nid)
    chats = s.setdefault("chats", {})
    vecchio_info = chats.pop(vid, None)
    if vecchio_info and nids not in chats:
        chats[nids] = {"titolo": vecchio_info.get("titolo") or "", "tipo": "supergroup"}
    elif nids in chats:
        chats[nids]["tipo"] = "supergroup"
    nuovi_dest = []
    visto_dest = set()
    for d in (s.get("inoltra_a") or []):
        val = nid if str(d) == vid else d
        if str(val) not in visto_dest:
            visto_dest.add(str(val))
            nuovi_dest.append(val)
    s["inoltra_a"] = nuovi_dest
    if any(str(x) == vid for x in (s.get("fonti_escluse") or [])):
        s["fonti_escluse"] = [nids if str(x) == vid else x for x in s["fonti_escluse"]]
    for voce in (s.get("coda_inoltro") or []):
        if str(voce.get("d")) == vid:
            voce["d"] = nid
        if str(voce.get("f")) == vid:
            voce["f"] = nid
    if vid in (s.get("bot_ruolo") or {}):
        s["bot_ruolo"].pop(vid, None)
    if vid in (s.get("admin") or {}):
        s["admin"].pop(vid, None)
    print("chat migrata a supergruppo: {} -> {}".format(vid, nid))


def aggiorna_admin(s: dict) -> None:
    """Ricorda chi sono gli amministratori di ogni gruppo e il ruolo del bot."""
    me = _mio_bot()
    bot_id = me.get("id")
    for dest in list(s.get("inoltra_a") or []):
        try:
            did = int(dest)
        except (TypeError, ValueError):
            continue
        if did < 0 and str(did) not in (s.get("chats") or {}):
            s.setdefault("chats", {})[str(did)] = {"titolo": "", "tipo": "supergroup" if str(did).startswith("-100") else "group"}
    for chat, info in list((s.get("chats") or {}).items()):
        if (info or {}).get("tipo") == "private" or str(chat).isdigit():
            continue
        if _e_fonte_esclusa(chat, s):
            (s.get("chats") or {}).pop(chat, None)
            continue
        try:
            rc = tg("getChat", chat_id=int(chat))
            cr = rc.get("result") or {}
            if cr.get("id"):
                agg = dict(info or {})
                agg["titolo"] = cr.get("title") or agg.get("titolo") or ""
                agg["tipo"] = cr.get("type") or agg.get("tipo") or "supergroup"
                s["chats"][chat] = agg
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            nuovo_cid = (corpo.get("parameters") or {}).get("migrate_to_chat_id")
            if nuovo_cid:
                _migra_chat_supergruppo(chat, nuovo_cid, s)
                continue
        except Exception:
            pass
        if bot_id:
            try:
                ruolo = _aggiorna_ruolo_chat(chat, s)
                if ruolo and ruolo.get("stato") in ("left", "kicked"):
                    (s.get("bot_ruolo") or {}).pop(str(chat), None)
                    (s.get("admin") or {}).pop(str(chat), None)
                    if _e_destinazione_inoltro(chat, s):
                        print("ATTENZIONE: il bot non e' ancora dentro alla destinazione {} ({})!".format(
                            ((s.get("chats") or {}).get(str(chat)) or {}).get("titolo") or "Mio", chat))
                    continue
            except Exception as e:
                print("ruolo bot in {} non letto: {}".format(chat, e))
        try:
            ris = tg("getChatAdministrators", chat_id=int(chat))
            s.setdefault("admin", {})[chat] = [
                (m.get("user") or {}).get("id") for m in ris.get("result", [])
                if (m.get("user") or {}).get("id")
            ]
        except Exception as e:
            print("admin di {} non letti: {}".format(chat, e))
    _sincronizza_destinazione_mio(s)
    _proprietari_privati(s)


def cancella_foto(msg: dict, s: dict) -> None:
    """Cancella le foto mandate dai membri semplici (non dagli amministratori)."""
    if not s.get("cancella_foto", True) or not msg.get("photo"):
        return
    chat_id = (msg.get("chat") or {}).get("id")
    chi = (msg.get("from") or {}).get("id")
    if not chat_id or not chi or _e_destinazione_inoltro(chat_id, s) or _e_fonte_esclusa(chat_id, s) or not _bot_e_moderatore(chat_id, s):
        return
    if chi == 1087968824 or (msg.get("sender_chat") or {}).get("id") == chat_id:
        return
    if chi in (s.get("admin", {}).get(str(chat_id)) or []):
        return
    try:
        tg("deleteMessage", chat_id=chat_id, message_id=msg.get("message_id"))
        s["foto_cancellate"] = s.get("foto_cancellate", 0) + 1
        print("foto cancellata in {} (msg {})".format(chat_id, msg.get("message_id")))
    except urllib.error.HTTPError as e:
        print("foto non cancellata: {} {}".format(e.code, ""))
    except (urllib.error.URLError, OSError) as e:
        print("rete ballerina mentre cancellavo la foto: {}".format(e))


def cancella_servizio(msg: dict, s: dict) -> None:
    """Cancella subito i messaggi di servizio di Telegram (es. entrato/uscito/fissato)."""
    if not s.get("cancella_servizio", True):
        return
    chat = msg.get("chat") or {}
    if chat.get("type") not in ("group", "supergroup"):
        return
    if not e_servizio(msg):
        return
    chat_id = chat.get("id")
    mid = msg.get("message_id")
    if not chat_id or not mid or _e_destinazione_inoltro(chat_id, s) or _e_fonte_esclusa(chat_id, s) or not _bot_e_moderatore(chat_id, s):
        return
    try:
        tg("deleteMessage", chat_id=chat_id, message_id=mid)
        print("servizio cancellato in {} (msg {})".format(chat_id, mid))
    except urllib.error.HTTPError as e:
        print("servizio non cancellato: {}".format(e.code))
    except (urllib.error.URLError, OSError) as e:
        print("rete ballerina mentre cancellavo servizio: {}".format(e))


def _secondi_alla_prossima_coda(s: dict) -> float | None:
    """Tra quanti secondi una coda diventa dovuta (None se non c'e nulla in attesa)."""
    adesso = time.time()
    candidati = []
    if s.get("coda_inoltro") or s.get("recupero"):
        candidati += [t - adesso for t in _PROSSIMO_INOLTRO.values()]
        candidati += [t - adesso for t in (_INOLTRO_RIPRESA, _RIPRESA) if t > adesso]
    if s.get("scambi_attesa"):
        candidati += [t - adesso for t in _PROSSIMO_SCAMBIO.values()]
        if _SCAMBIO_RIPRESA > adesso:
            candidati.append(_SCAMBIO_RIPRESA - adesso)
    if s.get("sblocco_tutti"):
        candidati += [t - adesso for t in (_SBLOCCO_RIPRESA, _PROSSIMO_SBLOCCO) if t > adesso]
    if not candidati:
        return None
    return max(0.0, min(candidati))


def ciclo(s: dict, secondi: int) -> None:
    global _COPIATI_GIRO
    _COPIATI_GIRO = 0
    fine = time.time() + secondi
    if not s.get("ultimo_update"):
        # primo avvio: salta tutto quello che si e accumulato, parti da adesso
        try:
            ris = tg("getUpdates", offset=-1, limit=1, timeout=0)
            for upd in ris.get("result", []):
                s["ultimo_update"] = upd["update_id"] + 1
            print("arretrato saltato, riparto da update {}".format(s["ultimo_update"]))
        except Exception as e:
            print("salto arretrato non riuscito: {}".format(e))
    aggiorna_admin(s)
    registra_comandi(s)
    while time.time() < fine:
        adesso = time.time()
        benv_vicino = any(
            adesso - float(v.get("t") or 0) >= BENVENUTO_AUTO_ELIMINA_SEC - 20
            for v in (s.get("benvenuti_da_cancellare") or [])
        )
        avviso_vicino = any(
            int(v.get("scartati", 0)) > int(v.get("inviati_scartati", 0))
            or (v.get("mid") and float(v.get("scadenza_del") or 0) - adesso <= 20)
            for v in (s.get("avvisi_doppioni") or {}).values()
        )
        prossima_coda = _secondi_alla_prossima_coda(s)
        if prossima_coda is not None:
            # dormi in getUpdates solo fino a quando una coda diventa dovuta
            attesa_poll = max(0, min(2, int(prossima_coda + 0.999)))
        elif (
            _utente_ha_scambio_disponibile(s)
            or s.get("coda_cancellazioni")
            or benv_vicino
            or avviso_vicino
        ):
            attesa_poll = 2
        else:
            attesa_poll = 20
        try:
            ris = tg("getUpdates", offset=s["ultimo_update"] or None, timeout=attesa_poll)
        except (urllib.error.URLError, RuntimeError) as e:
            print("getUpdates: {}".format(e))
            time.sleep(5)
            continue
        for upd in ris.get("result", []):
            s["ultimo_update"] = upd["update_id"] + 1
            if upd.get("my_chat_member"):
                try:
                    _gestisci_mio_ruolo(upd["my_chat_member"], s)
                except Exception as e:
                    print("my_chat_member saltato: {}".format(e))
                continue
            cq = upd.get("callback_query")
            if cq:
                try:
                    gestisci_callback(cq, s)
                except Exception as e:
                    print("callback saltato: {}".format(e))
                continue
            msg = upd.get("message") or upd.get("channel_post") or {}
            if msg and e_arretrato(msg):
                # messaggio vecchio (arretrato): non lo cancello, non lo inoltro, non do il benvenuto
                continue
            if msg:
                try:
                    annota_chat(msg, s)
                    ricorda_nome(msg, s)
                    cancella_foto(msg, s)
                    benvenuto(msg, s)
                    cancella_servizio(msg, s)
                    conta_video(msg, s)
                    if s["attivo"]:
                        gestisci(msg, s)
                    comandi(msg, s)
                except Exception as e:  # un messaggio non deve fermare l'ascolto
                    print("salto un messaggio: {}".format(e))
        if len(ris.get("result", [])) < 50:
            controlla_scadenze(s)
        cancella_benvenuti_scaduti(s)
        processa_cancellazioni(s)
        processa_avvisi_doppioni(s)
        processa_inoltri(s)
        processa_notifiche_mezzanotte(s)
        processa_scambi(s)
        recupero(s)
        processa_sblocco_tutti(s)
        salva(s)
        prossima_coda = _secondi_alla_prossima_coda(s)
        if prossima_coda is not None and prossima_coda <= 0:
            time.sleep(0.1)  # code gia dovute: giro rapido senza martellare Telegram
        elif prossima_coda is None and not _utente_ha_scambio_disponibile(s):
            time.sleep(1)
    cancella_benvenuti_scaduti(s)
    processa_cancellazioni(s)
    processa_avvisi_doppioni(s)
    processa_scambi(s)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Anti-doppioni per gruppi Telegram")
    p.add_argument("--loop", action="store_true", help="ascolta e cancella (default)")
    p.add_argument("--stato", action="store_true", help="riepilogo")
    p.add_argument("--pulisci", action="store_true", help="svuota la memoria dei video visti")
    a = p.parse_args(argv)

    s = carica()
    if a.stato:
        print("doppioni cancellati: {}".format(s["cancellati"]))
        print("video in memoria: {}".format(len(s["visti"])))
        print("attivo: {}".format(s["attivo"]))
        return 0
    if a.pulisci:
        s["visti"] = {}
        controlla_scadenze(s)
        recupero(s)
        salva(s, forza=True)
        time.sleep(1)
        print("memoria svuotata")
        return 0
    ciclo(s, SECONDI_ASCOLTO)
    salva(s, forza=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
