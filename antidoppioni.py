#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
antidoppioni.py — Bot Telegram di moderazione e anti-doppioni per gruppi.

Funzioni:
  1. Individua e cancella i video doppioni nel gruppo tramite:
     - file_unique_id e origine inoltro;
     - dimensione + durata + risoluzione;
     - firma visiva percettiva della thumbnail (dHash + aHash + struttura YCbCr);
     - nome file + dimensione.
  2. Risponde ai comandi SOLO agli amministratori del gruppo:
     - /ban (in risposta a un messaggio, o /ban @username / ID)
     - /unban (in risposta a un messaggio, o /unban @username / ID)
     - /regole (mostra le regole o imposta quota: es. /regole 50 30, /regole off)
     - /stato (riepilogo video in memoria e doppioni cancellati)
     - /aiuto (guida rapida)
  3. Regola automatica video/minuti: i nuovi utenti devono inviare N video validi entro M minuti
     (predefinito 50 video entro 30 minuti), altrimenti vengono bannati automaticamente.
  4. Segnalazioni con @admin: quando un utente risponde a un messaggio con @admin,
     conferma nel gruppo e invia una notifica privata agli admin con il messaggio taggato.
  5. Banna automaticamente i membri non admin che scrivono link o username di gruppi/canali/bot
     (cancellando anche il messaggio).
  6. Tagga e dà il benvenuto ai nuovi membri con il regolamento e cancella in automatico
     sia i messaggi di servizio di Telegram che i messaggi di benvenuto dopo 3 minuti.

Solo libreria standard Python.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from html import escape

TELEGRAM_TOKEN = (os.environ.get("TELEGRAM_TOKEN") or "").strip()
STATO = (os.environ.get("STATO") or "doppioni-stato.json").strip()
SECONDI_ASCOLTO = int(os.environ.get("SECONDI_ASCOLTO") or 420)
TG = "https://api.telegram.org/bot{}/{}"
TG_FILE = "https://api.telegram.org/file/bot{}/{}"

META_BUCKET_MAX = 2500
ARRETRATO_MAX = 14400  # secondi: messaggi più vecchi (4 ore) vengono ignorati
AUTO_ELIMINA_SEC = 180  # 3 minuti: elimina messaggi di servizio e di benvenuto
AVVISO_VIDEO_SEC = 300  # 5 minuti dall'ultimo video: avvisa se ha finito o meno
ESTENSIONE_VIDEO_SEC = 300  # ogni video valido sposta la scadenza quota di 5 minuti
ESTENSIONE_MAX_SEC = 600  # tetto totale: la scadenza si allunga al massimo di 10 minuti
AVVISO_PRE_BAN_SEC = 60  # avviso taggato 1 minuto prima della scadenza quota
MARGINE_POST_AVVISO_SEC = 60  # se l'avviso parte a scadenza già passata, 1 minuto prima del ban
AVVISO_DOPPIONE_SEC = 60  # anti-spam: massimo un avviso doppione per utente al minuto
CANCELLA_MAX_LOTE = 25
ADMIN_CACHE_SEC = 300
RUOLO_CACHE_SEC = 60
USERNAME_CACHE_SEC = 3600

PROPRIETARI_ID = {8798296477, 9079835533}  # Francesco: controlla il bot anche se non e admin del gruppo

REGOLE_VIDEO_DEFAULT = 50
REGOLE_MINUTI_DEFAULT = 30

TESTO_BENVENUTO = (
    "Benvenuto nel gruppo {}."
)
TESTO_BENVENUTO_QUOTA = (
    "Benvenuto nel gruppo {}. "
    "Devi mandare almeno <b>{} video entro {} minuti</b> dall'ingresso, altrimenti verrai bannato. "
    "Ogni video che mandi ti dà <b>5 minuti in più</b>, fino a un massimo di <b>10 minuti extra</b>. "
    "Controllerò i video che invierai, ti avviserò quando avrai raggiunto <b>{} video</b>."
)
TESTO_BENVENUTO_RIPRENDI = (
    "Benvenuto nel gruppo {}. "
    "Riprendi da <b>{}/{}</b> video già inviati: devi mandarne altri <b>{} entro {} minuti</b>, altrimenti verrai bannato. "
    "Ogni video che mandi ti dà <b>5 minuti in più</b>, fino a un massimo di <b>10 minuti extra</b>. "
    "Controllerò i video che invierai, ti avviserò quando avrai raggiunto <b>{} video</b>."
)


def _regola_chat(chat_id, s: dict) -> dict:
    cfg = (s.get("regole") or {}).get(str(chat_id))
    if isinstance(cfg, dict) and "attiva" in cfg:
        return {
            "attiva": bool(cfg.get("attiva")),
            "video": max(1, int(cfg.get("video") or REGOLE_VIDEO_DEFAULT)),
            "minuti": max(1, int(cfg.get("minuti") or REGOLE_MINUTI_DEFAULT)),
        }
    return {
        "attiva": True,
        "video": REGOLE_VIDEO_DEFAULT,
        "minuti": REGOLE_MINUTI_DEFAULT,
    }


def _testo_regole(chat_id, s: dict) -> str:
    cfg = _regola_chat(chat_id, s)
    if cfg["attiva"]:
        riga_quota = (
            "• Gli utenti verranno bannati se non inviano almeno <b>{} video entro {} minuti</b> dall'ingresso "
            "(ogni video inviato dà <b>5 minuti in più</b>, fino a un massimo di <b>10 minuti extra</b>; prima del ban arriva un avviso)."
        ).format(cfg["video"], cfg["minuti"])
    else:
        riga_quota = "• Nessun limite minimo di video all'ingresso (controllo disattivato)."
    return (
        "📜 <b>Regole del gruppo</b>\n"
        "{}\n"
        "• Siete pregati di segnalare video/foto rispondendo al messaggio con il comando <code>@admin</code>.\n"
        "• È vietato inviare link o username di gruppi, canali o bot (ban automatico).\n"
        "• È vietato inviare video doppioni (vengono cancellati in automatico)"
    ).format(riga_quota)


def tg(metodo: str, **campi) -> dict:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN mancante")
    dati = urllib.parse.urlencode({k: v for k, v in campi.items() if v is not None}).encode()
    req = urllib.request.Request(TG.format(TELEGRAM_TOKEN, metodo), data=dati)
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _stato_vuoto() -> dict:
    return {
        "modalita_gruppo_v1": True,
        "visti": {},
        "meta_visti": {},
        "ultimo_update": 0,
        "cancellati": 0,
        "chats": {},
        "admin": {},
        "bot_ruolo": {},
        "nomi": {},
        "bannati": {},
        "regole": {},
        "prove_utenti": {},
        "video_utenti": {},
        "da_lasciare": [],
        "da_lasciare_forzato": [],
        "da_cancellare_3m": [],
        "coda_cancellazioni": [],
    }


def _estrai_vecchi_gruppi(vecchio: dict) -> list[str]:
    if not isinstance(vecchio, dict):
        return []
    trovati = []
    for k in (vecchio.get("chats") or {}):
        if str(k).startswith("-"):
            trovati.append(str(k))
    for k in (vecchio.get("fonti") or []):
        if str(k).startswith("-"):
            trovati.append(str(k))
    inoltra = vecchio.get("inoltra_a")
    if inoltra and str(inoltra).startswith("-"):
        trovati.append(str(inoltra))
    visti_id = []
    for cid in trovati:
        if cid not in visti_id:
            visti_id.append(cid)
    return visti_id


def carica() -> dict:
    s = {}
    if os.path.exists(STATO):
        try:
            with open(STATO, encoding="utf-8") as f:
                s = json.load(f)
        except (OSError, json.JSONDecodeError):
            s = {}
    if not isinstance(s, dict) or not s.get("modalita_gruppo_v1"):
        vecchi_gruppi = _estrai_vecchi_gruppi(s if isinstance(s, dict) else {})
        # Azzera la memoria precedente una tantum al passaggio alla nuova modalità gruppo
        s = _stato_vuoto()
        if vecchi_gruppi:
            s["da_lasciare"] = vecchi_gruppi
        salva(s)
        print("memoria azzerata: pronto per la modalita gruppo")
        return s
    base = _stato_vuoto()
    for k, v in base.items():
        s.setdefault(k, v)
    return s


def salva(s: dict) -> None:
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
    with open(STATO, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1, sort_keys=True)


# --------------------------------------------------------------------------
# Video e riconoscimento doppioni (esatto + firma visiva thumbnail)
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
    """Restituisce i dati del video contenuto nel messaggio, se presente."""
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
    if doc and (
        mime.startswith("video/")
        or (doc.get("file_name") or "").lower().endswith((".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".3gp", ".flv", ".ts", ".mpeg", ".mpg"))
    ):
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
    blocchi_y_letti = 0
    blocchi_y_attesi = 0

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
            blocchi_y_attesi = mcu_cols * mcu_rows * comps[0]["h"] * comps[0]["v"]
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
                                    if cidx == 0:
                                        blocchi_y_letti += 1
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
                                            if cidx == 0:
                                                blocchi_y_letti += 1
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
    if 0 not in grids or blocchi_y_attesi <= 0 or blocchi_y_letti * 2 < blocchi_y_attesi:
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

        if confronto is not None:
            cos_y, mad_y, ah_dist, dh_dist, col_mad = confronto
            v1 = int(firma.get("var") or 0)
            v2 = int(prec.get("var") or 0)
            if v1 >= 9 and v2 >= 9:
                if ar_ok:
                    if durata > 0 and d_prec > 0:
                        diff_dur = abs(durata - d_prec)
                        if diff_dur <= 1 and (
                            (cos_y >= 0.80 and mad_y <= 1.75 and ah_dist <= 15 and col_mad <= 2.3)
                            or (cos_y >= 0.88 and mad_y <= 1.35 and col_mad <= 2.6)
                            or (cos_y >= 0.85 and mad_y <= 2.0 and ah_dist <= 12 and dh_dist <= 16 and col_mad <= 3.0)
                        ):
                            return "quasi:visivo:{}s/{}s".format(durata, d_prec)
                        if diff_dur <= 2 and cos_y >= 0.85 and mad_y <= 1.45 and ah_dist <= 11 and col_mad <= 1.9:
                            return "quasi:visivo:{}s/{}s".format(durata, d_prec)
                        if diff_dur > 2 and cos_y >= 0.85 and mad_y <= 1.40 and ah_dist <= 10 and col_mad <= 1.5:
                            return "quasi:visivo:{}s/{}s".format(durata, d_prec)
                    elif cos_y >= 0.86 and mad_y <= 1.15 and ah_dist <= 10 and col_mad <= 1.5:
                        return "quasi:visivo-doc"
                elif (durata == 0 or d_prec == 0 or abs(durata - d_prec) <= 4) and (
                    cos_y >= 0.86 and mad_y <= 1.25 and ah_dist <= 10 and col_mad <= 1.5
                ):
                    return "quasi:visivo-crop:{}s/{}s".format(durata, d_prec)
            elif min(v1, v2) >= 4 and ar_ok and durata > 0 and d_prec > 0 and abs(durata - d_prec) <= 1:
                if cos_y >= 0.88 and mad_y <= 1.25 and ah_dist <= 12 and dh_dist <= 16 and col_mad <= 1.8:
                    return "quasi:visivo-scuro:{}s/{}s".format(durata, d_prec)

        if not ar_ok:
            continue

        if chiaramente_diversi:
            if dim > 0 and b_prec > 0 and durata >= 5 and d_prec == durata and w > 0 and w == w_prec and h == h_prec:
                if abs(dim - b_prec) <= 1024:
                    return "quasi:size:{}".format(durata)
            continue

        stem_prec = prec.get("stem") or ""
        if stem and stem_prec and stem == stem_prec:
            if durata == 0 or d_prec == 0 or abs(durata - d_prec) <= 2:
                return "quasi:nome:{}".format(durata or d_prec)

        if dim >= 102400 and b_prec == dim and (durata == d_prec or durata == 0 or d_prec == 0):
            return "quasi:bytes:{}".format(dim)

        if durata >= 3 and d_prec == durata and dim > 0 and b_prec > 0:
            diff_b = abs(dim - b_prec)
            max_b = max(dim, b_prec)
            stesse_dim = (w > 0 and w == w_prec and h == h_prec)
            if stesse_dim and diff_b <= max(16384, int(max_b * 0.015)):
                return "quasi:size:{}|{}x{}".format(durata, w, h)
            t_prec = int(prec.get("t") or 0)
            if stesse_dim and durata >= 10 and td > 0 and t_prec > 0 and diff_b <= int(max_b * 0.35):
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


# --------------------------------------------------------------------------
# Bot info, permessi, admin, coda cancellazioni (3 min e 429)
# --------------------------------------------------------------------------

_BOT_INFO: dict | None = None
_ADMIN_CACHE_TS: dict[str, float] = {}
_RUOLO_CACHE_TS: dict[str, float] = {}
_USERNAME_TYPE_CACHE: dict[str, tuple[str, float]] = {}
_CANCELLA_RIPRESA = 0.0
_AUTO_DEL_RIPRESA = 0.0
_STOP_RICHIESTO = False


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


def e_arretrato(msg: dict) -> bool:
    return time.time() - float(msg.get("date") or 0) > ARRETRATO_MAX


def nome_utente(u: dict) -> str:
    return u.get("first_name") or u.get("username") or "utente"


def menzione(u: dict) -> str:
    uid = u.get("id")
    if not uid:
        return escape(nome_utente(u))
    return '<a href="tg://user?id={}">{}</a>'.format(uid, escape(nome_utente(u)))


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
            return True
        print("non riesco a cancellare {}: {} {}".format(mid, e.code, corpo.get("description", "")))
        return False
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        _accoda_cancellazione(chat_id, int(mid), s)
        return True


def processa_cancellazioni(s: dict) -> None:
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
                return
            coda.pop(0)
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            return


def _programma_cancellazione_3m(chat_id, mid: int | None, s: dict, t_msg: float | None = None) -> None:
    if not chat_id or not mid:
        return
    lista = s.setdefault("da_cancellare_3m", [])
    if any(str(v.get("chat")) == str(chat_id) and int(v.get("mid") or 0) == int(mid) for v in lista):
        return
    lista.append({"chat": chat_id, "mid": int(mid), "t": float(t_msg or time.time())})
    if len(lista) > 2000:
        del lista[:len(lista) - 2000]


def cancella_scaduti_3m(s: dict) -> None:
    """Cancella automaticamente i messaggi di servizio e di benvenuto dopo 3 minuti (180 s)."""
    global _AUTO_DEL_RIPRESA
    if time.time() < _AUTO_DEL_RIPRESA:
        return
    coda = s.get("da_cancellare_3m") or []
    if not coda:
        return
    adesso = time.time()
    rimasti = []
    modificato = False
    for idx, voce in enumerate(coda):
        t_invio = float(voce.get("t") or 0)
        if adesso - t_invio < AUTO_ELIMINA_SEC:
            rimasti.append(voce)
            continue
        chat_id = voce.get("chat")
        mid = voce.get("mid")
        if not chat_id or not mid:
            modificato = True
            continue
        try:
            tg("deleteMessage", chat_id=chat_id, message_id=int(mid))
            modificato = True
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            if e.code == 429:
                attesa = int(((corpo.get("parameters") or {}).get("retry_after")) or 10)
                _AUTO_DEL_RIPRESA = time.time() + max(5, min(attesa, 60))
                rimasti.extend(coda[idx:])
                modificato = True
                break
            modificato = True
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            rimasti.extend(coda[idx:])
            modificato = True
            break
    if modificato:
        s["da_cancellare_3m"] = rimasti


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
    cid = str(chat_id)
    s.setdefault("bot_ruolo", {})[cid] = ruolo
    _RUOLO_CACHE_TS[cid] = time.time()
    return ruolo


def _bot_puo_cancellare(chat_id, s: dict) -> bool:
    cid = str(chat_id or "")
    if not cid or cid.isdigit():
        return False
    ruolo = (s.get("bot_ruolo") or {}).get(cid)
    adesso = time.time()
    if ruolo is None or (not ruolo.get("cancella") and adesso - _RUOLO_CACHE_TS.get(cid, 0.0) >= RUOLO_CACHE_SEC):
        try:
            ruolo = _aggiorna_ruolo_chat(chat_id, s) or ruolo
        except Exception:
            pass
    return bool(ruolo and ruolo.get("stato") in ("administrator", "creator") and ruolo.get("cancella"))


def _bot_puo_bannare(chat_id, s: dict) -> bool:
    cid = str(chat_id or "")
    if not cid or cid.isdigit():
        return False
    ruolo = (s.get("bot_ruolo") or {}).get(cid)
    adesso = time.time()
    if ruolo is None or (not ruolo.get("banna") and adesso - _RUOLO_CACHE_TS.get(cid, 0.0) >= RUOLO_CACHE_SEC):
        try:
            ruolo = _aggiorna_ruolo_chat(chat_id, s) or ruolo
        except Exception:
            pass
    return bool(ruolo and ruolo.get("stato") in ("administrator", "creator") and ruolo.get("banna"))


def _admin_del_gruppo(chat_id, s: dict, forza: bool = False) -> list[int]:
    cid = str(chat_id or "")
    if not cid:
        return []
    adesso = time.time()
    admins = (s.get("admin") or {}).get(cid)
    if forza or admins is None or (adesso - _ADMIN_CACHE_TS.get(cid, 0.0) >= ADMIN_CACHE_SEC):
        try:
            ris = tg("getChatAdministrators", chat_id=int(cid))
            admins = [
                int((m.get("user") or {}).get("id"))
                for m in ris.get("result", [])
                if (m.get("user") or {}).get("id") and not (m.get("user") or {}).get("is_bot")
            ]
            s.setdefault("admin", {})[cid] = admins
            _ADMIN_CACHE_TS[cid] = adesso
        except Exception:
            if admins is None:
                admins = []
    return [int(x) for x in admins if x]


def _e_admin(chat: dict, user_id, s: dict, msg: dict | None = None) -> bool:
    tipo = (chat or {}).get("type") or ""
    if tipo not in ("group", "supergroup"):
        return False
    chat_id = (chat or {}).get("id")
    if not chat_id:
        return False
    if msg:
        sender_chat = msg.get("sender_chat") or {}
        if sender_chat.get("id") and str(sender_chat.get("id")) == str(chat_id):
            return True
    if user_id == 1087968824:  # GroupAnonymousBot (admin anonimo del gruppo)
        return True
    if user_id and int(user_id) in PROPRIETARI_ID:
        return True
    if not user_id:
        return False
    admins = _admin_del_gruppo(chat_id, s)
    if int(user_id) in admins:
        return True
    cid = str(chat_id)
    if time.time() - _ADMIN_CACHE_TS.get(cid, 0.0) >= 15:
        admins = _admin_del_gruppo(chat_id, s, forza=True)
        return int(user_id) in admins
    return False


def _ricorda_utente(u: dict | None, s: dict) -> None:
    if not u:
        return
    uid = u.get("id")
    if not uid or u.get("is_bot") or int(uid) in (777000, 1087968824):
        return
    nomi = s.setdefault("nomi", {})
    nomi[str(uid)] = {
        "u": (u.get("username") or "").lower(),
        "n": u.get("first_name") or "",
    }
    if len(nomi) > 5000:
        for k in list(nomi)[:1000]:
            nomi.pop(k, None)


def ricorda_nome(msg: dict, s: dict) -> None:
    _ricorda_utente(msg.get("from"), s)
    rep = msg.get("reply_to_message") or {}
    _ricorda_utente(rep.get("from"), s)
    for u in (msg.get("new_chat_members") or []):
        _ricorda_utente(u, s)


def annota_chat(msg: dict, s: dict) -> None:
    c = msg.get("chat") or {}
    cid = c.get("id")
    if cid and c.get("type") in ("group", "supergroup"):
        nuovo = str(cid) not in (s.get("chats") or {})
        s.setdefault("chats", {})[str(cid)] = {
            "titolo": c.get("title") or "",
            "tipo": c.get("type"),
        }
        if nuovo:
            registra_comandi(s)


def _dimentica_chat(chat_id, s: dict) -> None:
    cid = str(chat_id or "")
    if not cid:
        return
    (s.get("bot_ruolo") or {}).pop(cid, None)
    (s.get("admin") or {}).pop(cid, None)
    (s.get("chats") or {}).pop(cid, None)
    # Uscita chiesta dal proprietario il 2027-01-01 (temporaneo, da rimuovere
    # dopo l'uscita): regole e contatori del gruppo vanno preservati.
    if cid != "-1003600771044":
        (s.get("regole") or {}).pop(cid, None)
        prove = s.get("prove_utenti") or {}
        for k in [k for k, v in prove.items() if str((v or {}).get("chat")) == cid]:
            prove.pop(k, None)
        vu = s.get("video_utenti") or {}
        for k in [k for k in vu if k.startswith(cid + ":")]:
            vu.pop(k, None)
    if s.get("da_cancellare_3m"):
        s["da_cancellare_3m"] = [v for v in s["da_cancellare_3m"] if str(v.get("chat")) != cid]
    if s.get("coda_cancellazioni"):
        s["coda_cancellazioni"] = [v for v in s["coda_cancellazioni"] if str(v.get("c")) != cid]
    if s.get("da_lasciare"):
        s["da_lasciare"] = [x for x in s["da_lasciare"] if str(x) != cid]



def _gestisci_mio_ruolo(mcm: dict, s: dict) -> None:
    chat = (mcm or {}).get("chat") or {}
    chat_id = chat.get("id")
    titolo = chat.get("title") or ""
    if not chat_id or chat.get("type") not in ("group", "supergroup"):
        return
    ocm = mcm.get("old_chat_member") or {}
    old_st = ocm.get("status") or ""
    ncm = mcm.get("new_chat_member") or {}
    new_st = ncm.get("status") or ""
    if new_st in ("left", "kicked"):
        _dimentica_chat(chat_id, s)
        print("rimosso dal gruppo {} ({})".format(chat_id, titolo))
        return
    if new_st not in ("administrator", "creator"):
        # Resta nel gruppo anche senza essere admin: per moderare
        # (cancellare/bannare) gli servono comunque i permessi admin.
        s.setdefault("chats", {})[str(chat_id)] = {
            "titolo": titolo,
            "tipo": chat.get("type"),
        }
        _aggiorna_ruolo_chat(chat_id, s, ncm)
        registra_comandi(s)
        return
    s.setdefault("chats", {})[str(chat_id)] = {
        "titolo": titolo,
        "tipo": chat.get("type"),
    }
    _aggiorna_ruolo_chat(chat_id, s, ncm)
    _admin_del_gruppo(chat_id, s, forza=True)


def aggiorna_admin(s: dict) -> None:
    bot_id = _mio_bot().get("id")
    restano = []
    # Uscita da tutti i gruppi chiesta dal proprietario il 2027-01-01:
    # lo stato live e' troppo grande per essere ripubblicato intero, quindi
    # l'ID del gruppo attuale viene aggiunto qui; da rimuovere dopo l'uscita.
    # Stessa richiesta: azzerare memoria video e lista bannati (temporaneo).
    s["visti"] = {}
    s["meta_visti"] = {}
    s["bannati"] = {}
    s["cancellati"] = 0
    s["nomi"] = {}
    s["video_utenti"] = {}
    s["prove_utenti"] = {}
    _uscita_proprietario = [-1003600771044]
    _da_lasciare = list(s.get("da_lasciare_forzato") or [])
    for _cid in _uscita_proprietario:
        if _cid not in _da_lasciare and str(_cid) not in _da_lasciare:
            _da_lasciare.append(_cid)
    for cid in _da_lasciare:
        if not str(cid).startswith("-"):
            continue
        try:
            tg("leaveChat", chat_id=int(cid))
            print("uscito dal gruppo {} su richiesta del proprietario".format(cid))
        except urllib.error.HTTPError as e:
            if e.code not in (400, 403):
                restano.append(cid)
                continue
        except Exception:
            restano.append(cid)
            continue
        # Preserva regole e contatori del gruppo: esce solo dai gruppi,
        # memoria video, bannati e regole restano nello stato.
        _regola = (s.get("regole") or {}).get(str(cid))
        _prove = {k: v for k, v in (s.get("prove_utenti") or {}).items()
                  if str((v or {}).get("chat")) == str(cid)}
        _vu = {k: v for k, v in (s.get("video_utenti") or {}).items()
               if k.startswith(str(cid) + ":")}
        _dimentica_chat(cid, s)
        if _regola is not None:
            s.setdefault("regole", {})[str(cid)] = _regola
        if _prove:
            s.setdefault("prove_utenti", {}).update(_prove)
        if _vu:
            s.setdefault("video_utenti", {}).update(_vu)
    s["da_lasciare_forzato"] = restano
    for chat in list((s.get("chats") or {}).keys()):
        if str(chat).startswith("-"):
            _admin_del_gruppo(chat, s, forza=True)


# --------------------------------------------------------------------------
# Messaggi di servizio e benvenuto (cancellazione automatica dopo 3 minuti)
# --------------------------------------------------------------------------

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


def _invia(testo: str, chat_id, reply_to: int | None = None, disable_preview: bool = False) -> int | None:
    for tentativo in (1, 2):
        try:
            ris = tg(
                "sendMessage",
                chat_id=chat_id,
                text=testo,
                parse_mode="HTML",
                reply_to_message_id=reply_to,
                disable_web_page_preview="true" if disable_preview else None,
            )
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
                time.sleep(max(2, min(attesa, 60)))
                continue
            print("invio messaggio fallito in {}: {} {}".format(chat_id, e.code, corpo.get("description", "")))
            return None
        except (urllib.error.URLError, OSError):
            return None
    return None


def programma_servizio(msg: dict, s: dict) -> None:
    """Programma la cancellazione automatica dei messaggi di servizio Telegram dopo 3 minuti."""
    chat = msg.get("chat") or {}
    if chat.get("type") not in ("group", "supergroup"):
        return
    if not e_servizio(msg):
        return
    chat_id = chat.get("id")
    mid = msg.get("message_id")
    if chat_id and mid:
        _programma_cancellazione_3m(chat_id, mid, s, t_msg=float(msg.get("date") or time.time()))


def benvenuto(msg: dict, s: dict) -> None:
    """Tagga e dà il benvenuto ai nuovi membri, cancellando il messaggio dopo 3 minuti."""
    chat = msg.get("chat") or {}
    if chat.get("type") not in ("group", "supergroup"):
        return
    if time.time() - float(msg.get("date") or 0) > 600:
        return
    chat_id = chat.get("id")
    nuovi = [u for u in (msg.get("new_chat_members") or []) if not u.get("is_bot")]
    if not chat_id or not nuovi:
        return
    cfg = _regola_chat(chat_id, s)
    video_utenti = s.get("video_utenti") or {}
    nuovi_zero = []
    gia_completi = []
    riprendi = []
    for u in nuovi:
        uid = u.get("id")
        chiave = "{}:{}".format(chat_id, int(uid)) if uid else ""
        gia_fatti = int(video_utenti.get(chiave) or 0) if chiave else 0
        if not cfg["attiva"] or gia_fatti >= cfg["video"]:
            gia_completi.append(u)
        elif gia_fatti > 0:
            riprendi.append((u, gia_fatti))
        else:
            nuovi_zero.append(u)

    def _invia_blocco(lista_u: list[dict], testo_fn) -> None:
        for i in range(0, len(lista_u), 20):
            gruppo = lista_u[i:i + 20]
            tags = ", ".join(menzione(u) for u in gruppo)
            mid_benv = _invia(testo_fn(tags), chat_id)
            if mid_benv:
                _programma_cancellazione_3m(chat_id, mid_benv, s, t_msg=time.time())
            if len(lista_u) > 20:
                time.sleep(1)

    if nuovi_zero:
        _invia_blocco(
            nuovi_zero,
            lambda tags: TESTO_BENVENUTO_QUOTA.format(tags, cfg["video"], cfg["minuti"], cfg["video"]),
        )
    for u, gia_fatti in riprendi:
        mancanti = cfg["video"] - gia_fatti
        mid_benv = _invia(
            TESTO_BENVENUTO_RIPRENDI.format(
                menzione(u), gia_fatti, cfg["video"], mancanti, cfg["minuti"], cfg["video"]
            ),
            chat_id,
        )
        if mid_benv:
            _programma_cancellazione_3m(chat_id, mid_benv, s, t_msg=time.time())
    if gia_completi:
        _invia_blocco(gia_completi, lambda tags: TESTO_BENVENUTO.format(tags))


# --------------------------------------------------------------------------
# Anti-link e anti-username di gruppi/canali/bot (ban automatico)
# --------------------------------------------------------------------------

RE_URL = re.compile(
    r"(?:https?://\S+|www\.\S+|(?:t\.me|telegram\.me|telegram\.dog)/\S+|tg://\S+"
    r"|\b[a-z0-9-]{2,}\.(?:com|it|net|org|me|io|tv|gg|xyz|club|top|site|online|app|link|cc|co|ly|info|biz|ru|uk|de|fr|es|eu|live|pro|vip)(?:/\S*)?\b)",
    re.IGNORECASE,
)
RE_MENTION = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z][A-Za-z0-9_]{2,})")


def _estrai_entita_utf16(testo: str, ent: dict) -> str:
    if not testo:
        return ""
    off = int(ent.get("offset") or 0)
    ln = int(ent.get("length") or 0)
    if ln <= 0:
        return ""
    raw = testo.encode("utf-16-le")
    sub = raw[off * 2:(off + ln) * 2]
    return sub.decode("utf-16-le", "ignore")


def _tipo_chat_username(uname: str) -> str:
    low = uname.lower().lstrip("@")
    if not low:
        return ""
    adesso = time.time()
    cached = _USERNAME_TYPE_CACHE.get(low)
    if cached and (adesso - cached[1] < USERNAME_CACHE_SEC):
        return cached[0]
    tipo = ""
    try:
        ris = tg("getChat", chat_id="@" + low)
        tipo = ((ris.get("result") or {}).get("type") or "").lower()
    except Exception:
        tipo = ""
    _USERNAME_TYPE_CACHE[low] = (tipo, adesso)
    return tipo


def _trova_link_o_username_vietato(msg: dict, solo_caption: bool = False) -> str | None:
    bot_uname = (_mio_bot().get("username") or "").lower()
    if solo_caption:
        blocchi = [(msg.get("caption") or "", msg.get("caption_entities") or [])]
    else:
        blocchi = [
            (msg.get("text") or "", msg.get("entities") or []),
            (msg.get("caption") or "", msg.get("caption_entities") or []),
        ]
    for testo, entities in blocchi:
        if not testo and not entities:
            continue
        for ent in entities:
            etype = ent.get("type") or ""
            if etype in ("url", "text_link"):
                return "link"
            if etype == "mention":
                sub = _estrai_entita_utf16(testo, ent).lstrip("@").lower()
                if sub and sub not in (bot_uname, "admin"):
                    if sub.endswith("bot"):
                        return "username bot"
                    if _tipo_chat_username(sub) in ("group", "supergroup", "channel"):
                        return "username gruppo/canale"
        if testo and RE_URL.search(testo):
            return "link"
        if testo:
            for m in RE_MENTION.finditer(testo):
                sub = m.group(1).lower()
                if sub in (bot_uname, "admin"):
                    continue
                if sub.endswith("bot"):
                    return "username bot"
                if _tipo_chat_username(sub) in ("group", "supergroup", "channel"):
                    return "username gruppo/canale"
    return None


def _ha_media(msg: dict) -> bool:
    return any(msg.get(campo) for campo in (
        "video", "animation", "video_note", "photo", "document", "audio", "voice",
    ))


def controlla_link_e_username(msg: dict, s: dict) -> bool:
    """Link/username vietati: nei messaggi di testo cancella e banna.

    Se il link si trova solo nella descrizione (caption) di un video o
    altro media, elimina solo quel messaggio senza bannare l'utente:
    il video non conta per la quota e non estende la scadenza.
    Ritorna True se il messaggio e' stato gestito (ban o sola
    cancellazione), cosi' il chiamante salta conteggio quota e doppioni.
    """
    chat = msg.get("chat") or {}
    if chat.get("type") not in ("group", "supergroup"):
        return False
    chat_id = chat.get("id")
    u = msg.get("from") or {}
    uid = u.get("id")
    if not chat_id or not uid:
        return False
    if int(uid) in (777000, 1087968824):
        return False
    if _e_admin(chat, uid, s, msg):
        return False
    motivo = _trova_link_o_username_vietato(msg)
    if not motivo:
        return False
    if _ha_media(msg) and _trova_link_o_username_vietato(msg, solo_caption=True):
        # Link/username solo nella descrizione del media: si elimina
        # solo il video/messaggio, nessun ban e nessuna quota.
        _elimina_o_accoda(chat_id, msg.get("message_id"), s)
        print("eliminato media con {} in caption da {} in {} (nessun ban)".format(motivo, uid, chat_id))
        return True
    _elimina_o_accoda(chat_id, msg.get("message_id"), s)
    if not _bot_puo_bannare(chat_id, s):
        print("trovato {} da {} in {} ma il bot non ha il permesso di bannare".format(motivo, uid, chat_id))
        return True
    try:
        tg("banChatMember", chat_id=chat_id, user_id=int(uid))
        s.setdefault("bannati", {})[str(uid)] = {
            "chat": chat_id,
            "il": date.today().isoformat(),
            "motivo": motivo,
        }
        print("bannato {} in {} per {}".format(uid, chat_id, motivo))
        mid_avv = _invia("🚫 {} bannato per aver inviato un {} non consentito.".format(menzione(u), motivo), chat_id)
        if mid_avv:
            _programma_cancellazione_3m(chat_id, mid_avv, s, t_msg=time.time())
    except urllib.error.HTTPError as e:
        print("ban automatico fallito per {} in {}: {}".format(uid, chat_id, e.code))
    except (urllib.error.URLError, OSError):
        pass
    return True


# --------------------------------------------------------------------------
# Controllo video doppioni in gruppo
# --------------------------------------------------------------------------

def _contatori_inviati(prova: dict, fatti_validi: int) -> tuple[int, int]:
    """Totale video inviati e doppioni cancellati registrati nella prova.

    Le prove gia' in corso nello stato live possono non avere i campi:
    in quel caso si parte dai video validi attuali (i doppioni cancellati
    prima di questa modifica non sono recuperabili) e si conta da li'.
    """
    doppioni = int(prova.get("doppioni_cancellati") or 0)
    if prova.get("inviati_totali") is None:
        prova["inviati_totali"] = fatti_validi + doppioni
    prova["doppioni_cancellati"] = doppioni
    return int(prova["inviati_totali"]), doppioni


def avvisa_doppione_prova(msg: dict, s: dict) -> None:
    """Registra un doppione cancellato e avvisa solo a quota totale raggiunta.

    I doppioni non contano per la quota, ma l'avviso non parte ai primi
    doppioni: parte solo quando l'utente ha inviato in totale (validi +
    doppioni cancellati) un numero di video pari alla quota e i validi
    sono ancora sotto quota, cioe' quando puo' credere di aver finito e
    invece gli mancano ancora video. Dopo l'avviso, altri doppioni possono
    farne partire uno nuovo, massimo uno al minuto per utente. Nessun
    avviso fuori prova o a quota completata.
    """
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    u = msg.get("from") or {}
    uid = u.get("id")
    if not chat_id or not uid or int(uid) in (777000, 1087968824):
        return
    chiave = "{}:{}".format(chat_id, int(uid))
    prova = (s.get("prove_utenti") or {}).get(chiave)
    if not prova or prova.get("completato"):
        return
    target = int(prova.get("target") or REGOLE_VIDEO_DEFAULT)
    fatti = int((s.get("video_utenti") or {}).get(chiave) or prova.get("video") or 0)
    if fatti >= target:
        return
    inviati, doppioni = _contatori_inviati(prova, fatti)
    inviati += 1
    doppioni += 1
    prova["inviati_totali"] = inviati
    prova["doppioni_cancellati"] = doppioni
    if inviati < target:
        return
    t_msg = float(msg.get("date") or time.time())
    ultimo = float(prova.get("ultimo_avviso_doppione_ts") or 0)
    if ultimo and t_msg - ultimo < AVVISO_DOPPIONE_SEC:
        return
    mancanti = target - fatti
    mid_avv = _invia(
        "⚠️ {}, hai inviato <b>{}</b> video ma <b>{}</b> sono stati cancellati "
        "perché <b>doppioni</b> e <b>non contano</b> per la quota. Hai "
        "<b>{}/{}</b> video validi, te ne mancano ancora <b>{}</b>.".format(
            menzione(u), inviati, doppioni, fatti, target, mancanti
        ),
        chat_id,
    )
    if mid_avv:
        prova["ultimo_avviso_doppione_ts"] = t_msg
        _programma_cancellazione_3m(chat_id, mid_avv, s, t_msg=time.time())


def gestisci_video(msg: dict, s: dict) -> bool:
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id or chat.get("type") not in ("group", "supergroup"):
        return False
    v = video_del_messaggio(msg)
    if not v:
        return False
    ks = chiavi(v)
    if not ks:
        return False
    doppio = next((k for k in ks if k in s["visti"]), None)
    firma = None
    if doppio is None:
        firma = firma_thumbnail(v)
        doppio = trova_quasi_doppione(v, s, firma)
    if doppio is None:
        oggi = date.today().isoformat()
        for k in ks:
            s["visti"][k] = {"d": oggi, "m": msg.get("message_id"), "c": chat_id}
        registra_meta_video(v, s, firma)
        return True
    if not _bot_puo_cancellare(chat_id, s):
        print("doppione rilevato in {} (msg {}, motivo {}) ma mancano i permessi di cancellazione".format(
            chat_id, msg.get("message_id"), doppio))
        return False
    if _elimina_o_accoda(chat_id, msg.get("message_id"), s):
        s["cancellati"] = int(s.get("cancellati") or 0) + 1
        print("doppione cancellato in {} (msg {}, motivo {})".format(chat_id, msg.get("message_id"), doppio))
        avvisa_doppione_prova(msg, s)
    return False


# --------------------------------------------------------------------------
# Controllo quota video per nuovi membri (es. /regole 50 30)
# --------------------------------------------------------------------------

def gestisci_ingressi_e_uscite_prova(msg: dict, s: dict) -> None:
    chat = msg.get("chat") or {}
    if chat.get("type") not in ("group", "supergroup"):
        return
    chat_id = chat.get("id")
    if not chat_id:
        return
    prove = s.setdefault("prove_utenti", {})

    uscito = msg.get("left_chat_member") or {}
    if uscito.get("id"):
        prove.pop("{}:{}".format(chat_id, uscito["id"]), None)

    nuovi = [u for u in (msg.get("new_chat_members") or []) if not u.get("is_bot")]
    if not nuovi:
        return
    cfg = _regola_chat(chat_id, s)
    if not cfg["attiva"]:
        return
    video_utenti = s.get("video_utenti") or {}
    t_msg = float(msg.get("date") or time.time())
    for u in nuovi:
        uid = u.get("id")
        if not uid or int(uid) in (777000, 1087968824):
            continue
        if _e_admin(chat, uid, s):
            continue
        chiave = "{}:{}".format(chat_id, int(uid))
        gia_fatti = int(video_utenti.get(chiave) or 0)
        if gia_fatti >= cfg["video"]:
            prove.pop(chiave, None)
            continue
        prove[chiave] = {
            "chat": chat_id,
            "uid": int(uid),
            "inizio": t_msg,
            "scadenza": t_msg + cfg["minuti"] * 60,
            "scadenza_originale": t_msg + cfg["minuti"] * 60,
            "target": cfg["video"],
            "minuti": cfg["minuti"],
            "video": gia_fatti,
            "inviati_totali": gia_fatti,
            "doppioni_cancellati": 0,
            "nome": nome_utente(u),
            "username": (u.get("username") or "").lower(),
        }


def _scadenza_originale(prova: dict) -> float:
    """Scadenza iniziale della prova, base per il tetto di estensione.

    Le prove gia' in corso nello stato live possono non avere il campo:
    in quel caso si ricava da inizio + minuti della regola.
    """
    originale = float(prova.get("scadenza_originale") or 0)
    if originale > 0:
        return originale
    inizio = float(prova.get("inizio") or 0)
    minuti = int(prova.get("minuti") or REGOLE_MINUTI_DEFAULT)
    if inizio > 0:
        return inizio + minuti * 60
    return float(prova.get("scadenza") or 0)


def conta_video_prova(msg: dict, s: dict) -> None:
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    u = msg.get("from") or {}
    uid = u.get("id")
    if not chat_id or not uid or int(uid) in (777000, 1087968824):
        return
    chiave = "{}:{}".format(chat_id, int(uid))
    video_utenti = s.setdefault("video_utenti", {})
    totale = int(video_utenti.get(chiave) or 0) + 1
    video_utenti[chiave] = totale
    if len(video_utenti) > 15000:
        for k in list(video_utenti)[:3000]:
            video_utenti.pop(k, None)

    prove = s.get("prove_utenti") or {}
    prova = prove.get(chiave)
    if not prova:
        return
    prova["video"] = totale
    # Totale inviati (validi + doppioni cancellati): serve per avvisare
    # solo quando il totale raggiunge la quota ma i validi sono sotto.
    # Per le prove senza i campi si parte dai validi prima di questo video.
    inviati, _doppioni = _contatori_inviati(prova, totale - 1)
    prova["inviati_totali"] = inviati + 1
    t_video = float(msg.get("date") or time.time())
    prova["ultimo_video_ts"] = t_video
    prova["avviso_5m_inviato"] = False
    # Ogni video arrivato prima della scadenza la sposta di 5 minuti in avanti
    # (solo finche' la quota non e' completata): chi sta mandando video non
    # viene bannato mentre carica. L'allungamento totale non puo' pero'
    # superare 10 minuti rispetto alla scadenza originale. Se la scadenza
    # si sposta davvero puo' ricevere un nuovo avviso pre-ban, quindi si
    # azzera il segno dell'avviso gia' mandato.
    target_pre = int(prova.get("target") or REGOLE_VIDEO_DEFAULT)
    scadenza = float(prova.get("scadenza") or 0)
    if not prova.get("completato") and totale < target_pre and scadenza > t_video:
        originale = _scadenza_originale(prova)
        if originale > 0:
            prova["scadenza_originale"] = originale
        tetto = originale + ESTENSIONE_MAX_SEC if originale > 0 else scadenza + ESTENSIONE_VIDEO_SEC
        nuova_scadenza = min(scadenza + ESTENSIONE_VIDEO_SEC, tetto)
        if nuova_scadenza > scadenza:
            prova["scadenza"] = nuova_scadenza
            prova.pop("avviso_pre_ban_scadenza", None)
    if u.get("first_name"):
        prova["nome"] = nome_utente(u)
    if u.get("username"):
        prova["username"] = (u.get("username") or "").lower()
    target = int(prova.get("target") or REGOLE_VIDEO_DEFAULT)
    if prova["video"] >= target and not prova.get("completato"):
        prova["completato"] = True
        print("utente {} ha completato la quota di {} video in {}".format(uid, target, chat_id))


def controlla_avvisi_video_5m(s: dict) -> None:
    """Dopo 5 minuti dall'ultimo video tagga l'utente dicendo se ha finito o meno, poi cancella dopo 3 min."""
    prove = s.get("prove_utenti") or {}
    if not prove:
        return
    adesso = time.time()
    for chiave, prova in list(prove.items()):
        t_last = float(prova.get("ultimo_video_ts") or 0)
        if t_last <= 0 or prova.get("avviso_5m_inviato"):
            continue
        if adesso - t_last < AVVISO_VIDEO_SEC:
            continue
        chat_id = prova.get("chat")
        uid = prova.get("uid")
        if not chat_id or not uid:
            prove.pop(chiave, None)
            continue
        cfg = _regola_chat(chat_id, s)
        if not cfg["attiva"]:
            prove.pop(chiave, None)
            continue
        target = int(prova.get("target") or cfg["video"])
        fatti = int(prova.get("video") or 0)
        scadenza = float(prova.get("scadenza") or 0)
        if fatti < target and scadenza > 0 and adesso >= scadenza:
            continue
        try:
            ris_m = tg("getChatMember", chat_id=int(chat_id), user_id=int(uid))
            st_m = (ris_m.get("result") or {}).get("status") or ""
            if st_m in ("left", "kicked", "administrator", "creator"):
                prove.pop(chiave, None)
                continue
        except urllib.error.HTTPError as e:
            if e.code == 400:
                prove.pop(chiave, None)
                continue
        except Exception:
            pass
        u_info = {
            "id": int(uid),
            "first_name": prova.get("nome") or "utente",
            "username": prova.get("username") or "",
        }
        tag = menzione(u_info)
        if fatti >= target:
            testo = "✅ {}, hai finito! Hai inviato <b>{}/{}</b> video richiesti.".format(tag, fatti, target)
            prove.pop(chiave, None)
        else:
            mancanti = target - fatti
            rimasti_min = max(1, int(math.ceil(max(0.0, scadenza - adesso) / 60.0)))
            testo = (
                "⏳ {}, non hai ancora finito: hai inviato <b>{}/{}</b> video "
                "(te ne mancano <b>{}</b>, tempo rimasto circa <b>{} min</b>)."
            ).format(tag, fatti, target, mancanti, rimasti_min)
            prova["avviso_5m_inviato"] = True
        mid_avv = _invia(testo, chat_id)
        if mid_avv:
            _programma_cancellazione_3m(chat_id, mid_avv, s, t_msg=time.time())


def controlla_scadenze_prove(s: dict) -> None:
    prove = s.get("prove_utenti") or {}
    if not prove:
        return
    adesso = time.time()
    for chiave, prova in list(prove.items()):
        scadenza = float(prova.get("scadenza") or 0)
        # Si entra in azione 1 minuto prima della scadenza, per l'avviso pre-ban.
        if adesso < scadenza - AVVISO_PRE_BAN_SEC:
            continue
        # Avviso gia' mandato per questa scadenza e tempo non ancora scaduto:
        # niente da fare finche' non arriva la scadenza (o un video la sposta).
        if adesso < scadenza and float(prova.get("avviso_pre_ban_scadenza") or 0) == scadenza:
            continue
        chat_id = prova.get("chat")
        uid = prova.get("uid")
        if not chat_id or not uid:
            prove.pop(chiave, None)
            continue
        cfg = _regola_chat(chat_id, s)
        if not cfg["attiva"]:
            prove.pop(chiave, None)
            continue
        target = int(prova.get("target") or cfg["video"])
        minuti = int(prova.get("minuti") or cfg["minuti"])
        fatti = int(prova.get("video") or 0)
        if fatti >= target:
            if not prova.get("ultimo_video_ts") or prova.get("avviso_5m_inviato"):
                prove.pop(chiave, None)
            continue
        if int(uid) in PROPRIETARI_ID or int(uid) in _admin_del_gruppo(chat_id, s):
            prove.pop(chiave, None)
            continue
        try:
            ris_m = tg("getChatMember", chat_id=int(chat_id), user_id=int(uid))
            st_m = (ris_m.get("result") or {}).get("status") or ""
            if st_m in ("left", "kicked", "administrator", "creator"):
                prove.pop(chiave, None)
                continue
        except urllib.error.HTTPError as e:
            if e.code == 400:
                prove.pop(chiave, None)
                continue
        except Exception:
            pass
        if not _bot_puo_bannare(chat_id, s):
            print("quota non raggiunta per {} in {} ma mancano i permessi di ban".format(uid, chat_id))
            prove.pop(chiave, None)
            continue
        # Avviso pre-ban: nessuno viene bannato senza essere stato taggato prima.
        # Parte 1 minuto prima della scadenza, una volta per scadenza. Se la
        # scadenza e' gia' passata senza avviso (bot ripartito, sessione
        # saltata), l'avviso parte subito e la scadenza slitta di 1 minuto.
        if float(prova.get("avviso_pre_ban_scadenza") or 0) != scadenza:
            if adesso >= scadenza:
                scadenza = adesso + MARGINE_POST_AVVISO_SEC
                prova["scadenza"] = scadenza
            prova["avviso_pre_ban_scadenza"] = scadenza
            u_info = {"id": int(uid), "first_name": prova.get("nome") or "utente", "username": prova.get("username") or ""}
            mancanti = target - fatti
            rimasti_sec = max(1, int(round(scadenza - adesso)))
            mid_avv = _invia(
                "⚠️ {}, ti mancano <b>{}</b> video per raggiungere la quota ({}/{}): "
                "hai circa <b>{} secondi</b>, altrimenti verrai bannato. "
                "Ogni video che mandi ti dà 5 minuti in più, fino a un massimo di 10 minuti extra.".format(
                    menzione(u_info), mancanti, fatti, target, rimasti_sec
                ),
                chat_id,
            )
            if mid_avv:
                _programma_cancellazione_3m(chat_id, mid_avv, s, t_msg=time.time())
            continue
        try:
            tg("banChatMember", chat_id=chat_id, user_id=int(uid))
            s.setdefault("bannati", {})[str(uid)] = {
                "chat": chat_id,
                "il": date.today().isoformat(),
                "motivo": "quota video non raggiunta ({}/{})".format(fatti, target),
            }
            u_info = {"id": int(uid), "first_name": prova.get("nome") or "utente", "username": prova.get("username") or ""}
            mid_avv = _invia(
                "🚫 {} bannato per non aver inviato {} video entro {} minuti ({}/{}).".format(
                    menzione(u_info), target, minuti, fatti, target
                ),
                chat_id,
            )
            if mid_avv:
                _programma_cancellazione_3m(chat_id, mid_avv, s, t_msg=time.time())
            print("bannato {} in {} per quota {}/{} in {} min".format(uid, chat_id, fatti, target, minuti))
            prove.pop(chiave, None)
        except urllib.error.HTTPError as e:
            print("ban quota fallito per {} in {}: {}".format(uid, chat_id, e.code))
            if e.code in (400, 403):
                prove.pop(chiave, None)
        except (urllib.error.URLError, OSError):
            pass


# --------------------------------------------------------------------------
# Segnalazione agli admin tramite risposta con @admin
# --------------------------------------------------------------------------

RE_TAG_ADMIN = re.compile(r"(?<![A-Za-z0-9_])@admin(?![A-Za-z0-9_])", re.IGNORECASE)
_SEGNALAZIONI_CACHE: dict[tuple[str, int], float] = {}


def _link_messaggio(chat: dict, mid: int | None) -> str:
    if not mid:
        return ""
    uname = (chat.get("username") or "").strip()
    if uname:
        return "https://t.me/{}/{}".format(uname, int(mid))
    cid_s = str(chat.get("id") or "")
    if cid_s.startswith("-100") and len(cid_s) > 4:
        return "https://t.me/c/{}/{}".format(cid_s[4:], int(mid))
    return ""


def _riassunto_messaggio(msg: dict) -> str:
    etichette = []
    for campo, nome in (
        ("video", "Video"),
        ("photo", "Foto"),
        ("animation", "GIF"),
        ("video_note", "Videomessaggio"),
        ("document", "File"),
        ("audio", "Audio"),
        ("voice", "Vocale"),
        ("sticker", "Sticker"),
    ):
        if msg.get(campo):
            etichette.append("[{}]".format(nome))
            break
    testo = (msg.get("text") or msg.get("caption") or "").strip()
    if testo:
        if len(testo) > 280:
            testo = testo[:277] + "..."
        etichette.append(escape(testo))
    return " ".join(etichette) if etichette else "[Messaggio]"


def gestisci_segnalazione_admin(msg: dict, s: dict) -> bool:
    """Se un utente risponde a un messaggio con @admin, conferma nel gruppo e notifica gli admin."""
    chat = msg.get("chat") or {}
    if chat.get("type") not in ("group", "supergroup"):
        return False
    testo = (msg.get("text") or msg.get("caption") or "").strip()
    if not testo or not RE_TAG_ADMIN.search(testo):
        return False
    rep = msg.get("reply_to_message") or {}
    rep_mid = rep.get("message_id")
    chat_id = chat.get("id")
    if not chat_id or not rep_mid:
        return False

    adesso = time.time()
    chiave_dedup = (str(chat_id), int(rep_mid))
    if adesso - _SEGNALAZIONI_CACHE.get(chiave_dedup, 0.0) < 5.0:
        return True
    _SEGNALAZIONI_CACHE[chiave_dedup] = adesso
    if len(_SEGNALAZIONI_CACHE) > 500:
        for k in list(_SEGNALAZIONI_CACHE)[:200]:
            _SEGNALAZIONI_CACHE.pop(k, None)

    _invia("✅ Segnalazione inviata.", chat_id, reply_to=msg.get("message_id"))

    admins = _admin_del_gruppo(chat_id, s)
    if not admins:
        admins = _admin_del_gruppo(chat_id, s, forza=True)
    bot_id = _mio_bot().get("id")

    titolo = chat.get("title") or "Gruppo"
    reporter = msg.get("from") or {}
    autore_rep = rep.get("from") or {}
    if autore_rep.get("id"):
        autore_txt = menzione(autore_rep)
    elif (rep.get("sender_chat") or {}).get("title"):
        autore_txt = escape(rep["sender_chat"]["title"])
    else:
        autore_txt = "Sconosciuto"

    righe = [
        "🚨 <b>Segnalazione @admin</b>",
        "• Gruppo: <b>{}</b>".format(escape(titolo)),
        "• Segnalato da: {}".format(menzione(reporter)),
        "• Messaggio di: {}".format(autore_txt),
        "• Contenuto: {}".format(_riassunto_messaggio(rep)),
    ]
    nota = RE_TAG_ADMIN.sub("", testo).strip()
    if nota:
        if len(nota) > 180:
            nota = nota[:177] + "..."
        righe.append("• Nota: {}".format(escape(nota)))
    link_msg = _link_messaggio(chat, rep_mid)
    if link_msg:
        righe.append('🔗 <a href="{}">Vai al messaggio segnalato</a>'.format(escape(link_msg)))
    notifica = "\n".join(righe)

    for admin_id in admins:
        if bot_id and int(admin_id) == int(bot_id):
            continue
        fwd_mid = None
        try:
            ris_fwd = tg(
                "forwardMessage",
                chat_id=int(admin_id),
                from_chat_id=chat_id,
                message_id=int(rep_mid),
            )
            mid_val = (ris_fwd.get("result") or {}).get("message_id")
            if isinstance(mid_val, int):
                fwd_mid = mid_val
        except Exception:
            pass
        _invia(notifica, int(admin_id), reply_to=fwd_mid, disable_preview=True)
    return True


# --------------------------------------------------------------------------
# Comandi gruppo (risponde SOLO agli admin del gruppo)
# --------------------------------------------------------------------------

COMANDI_ADMIN = [
    {"command": "ban", "description": "Banna un utente (rispondi al suo messaggio)"},
    {"command": "unban", "description": "Sbanna un utente (rispondi o scrivi ID/@nome)"},
    {"command": "regole", "description": "Imposta o mostra le regole (es. /regole 50 30)"},
    {"command": "stato", "description": "Video in memoria e doppioni cancellati"},
    {"command": "aiuto", "description": "Comandi disponibili per gli admin"},
]


def registra_comandi(s: dict | None = None) -> None:
    # Menu comandi visibile SOLO agli admin dei gruppi e ai proprietari
    # (PROPRIETARI_ID), anche se non sono admin: per loro si usa lo scope
    # chat_member su ogni gruppo conosciuto. Agli altri utenti: nessun menu.
    for scope_del in (
        {"type": "default"},
        {"type": "all_private_chats"},
        {"type": "all_group_chats"},
    ):
        try:
            tg("deleteMyCommands", scope=json.dumps(scope_del))
        except Exception:
            pass
    try:
        tg(
            "setMyCommands",
            commands=json.dumps(COMANDI_ADMIN, ensure_ascii=False),
            scope=json.dumps({"type": "all_chat_administrators"}),
        )
    except Exception as e:
        print("setMyCommands (admin): {}".format(e))
    for cid in list(((s or {}).get("chats") or {}).keys()):
        if not str(cid).startswith("-"):
            continue
        for uid in PROPRIETARI_ID:
            try:
                tg(
                    "setMyCommands",
                    commands=json.dumps(COMANDI_ADMIN, ensure_ascii=False),
                    scope=json.dumps({
                        "type": "chat_member",
                        "chat_id": int(cid),
                        "user_id": int(uid),
                    }),
                )
            except Exception as e:
                print("setMyCommands (proprietario in {}): {}".format(cid, e))


def _risolvi_target_utente(testo: str, msg: dict, s: dict) -> tuple[int | None, dict | None, str]:
    rep = msg.get("reply_to_message") or {}
    u_rep = rep.get("from") or {}
    if u_rep.get("id") and int(u_rep["id"]) not in (1087968824, 777000):
        return int(u_rep["id"]), u_rep, ""

    for ent in msg.get("entities") or []:
        if ent.get("type") == "text_mention" and (ent.get("user") or {}).get("id"):
            u = ent["user"]
            return int(u["id"]), u, ""

    pezzi = testo.split(None, 1)
    if len(pezzi) > 1:
        arg = pezzi[1].strip().split()[0].lstrip("@")
        if arg.isdigit():
            uid = int(arg)
            info = (s.get("nomi") or {}).get(str(uid))
            u_nota = {"id": uid, "first_name": (info or {}).get("n") if isinstance(info, dict) else None,
                      "username": (info or {}).get("u") if isinstance(info, dict) else None}
            return uid, u_nota, ""
        if arg:
            arg_low = arg.lower()
            for uid_s, info in (s.get("nomi") or {}).items():
                if isinstance(info, dict) and (info.get("u") or "").lower() == arg_low:
                    uid = int(uid_s)
                    return uid, {"id": uid, "first_name": info.get("n"), "username": info.get("u")}, ""
                if isinstance(info, str) and info.lower() == arg_low:
                    uid = int(uid_s)
                    return uid, {"id": uid, "username": info}, ""
            return None, None, arg
    return None, None, ""


def comandi(msg: dict, s: dict) -> None:
    testo = (msg.get("text") or "").strip()
    if not testo.startswith("/"):
        return
    chat = msg.get("chat") or {}
    if chat.get("type") not in ("group", "supergroup"):
        return
    chat_id = chat.get("id")
    caller_id = (msg.get("from") or {}).get("id")
    if not _e_admin(chat, caller_id, s, msg):
        return

    cmd = testo.split()[0].split("@")[0].lower()
    bot_id = _mio_bot().get("id")

    if cmd == "/ban":
        if not _bot_puo_bannare(chat_id, s):
            _invia("⚠️ Non ho il permesso di bannare gli utenti in questo gruppo.", chat_id)
            return
        uid, u_nota, label = _risolvi_target_utente(testo, msg, s)
        if uid is None:
            if label:
                _invia("Non trovo nessun utente chiamato @{} in memoria: rispondi a un suo messaggio con /ban.".format(escape(label)), chat_id)
            else:
                _invia("Rispondi al messaggio dell'utente da bannare con /ban.", chat_id)
            return
        if bot_id and int(uid) == int(bot_id):
            _invia("Non posso bannare me stesso.", chat_id)
            return
        if int(uid) in PROPRIETARI_ID or int(uid) in _admin_del_gruppo(chat_id, s):
            _invia("Non posso bannare un amministratore del gruppo.", chat_id)
            return
        try:
            tg("banChatMember", chat_id=chat_id, user_id=int(uid))
            s.setdefault("bannati", {})[str(uid)] = {
                "chat": chat_id,
                "il": date.today().isoformat(),
                "motivo": "ban manuale",
            }
            tag = menzione(u_nota or {"id": uid})
            _invia("🚫 Utente bannato: {}.".format(tag), chat_id)
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            _invia("Non riesco a bannare l'utente ({}).".format(escape(corpo.get("description") or str(e.code))), chat_id)

    elif cmd == "/unban":
        if not _bot_puo_bannare(chat_id, s):
            _invia("⚠️ Non ho il permesso di sbannare gli utenti in questo gruppo.", chat_id)
            return
        uid, u_nota, label = _risolvi_target_utente(testo, msg, s)
        if uid is None:
            if label:
                _invia("Non trovo @{} in memoria: rispondi a un suo vecchio messaggio o scrivi /unban ID.".format(escape(label)), chat_id)
            else:
                _invia("Rispondi a un messaggio dell'utente (o scrivi /unban @username / ID).", chat_id)
            return
        try:
            tg("unbanChatMember", chat_id=chat_id, user_id=int(uid), only_if_banned="true")
            (s.get("bannati") or {}).pop(str(uid), None)
            tag = menzione(u_nota or {"id": uid})
            _invia("✅ Utente sbannato: {}.".format(tag), chat_id)
        except urllib.error.HTTPError as e:
            corpo = {}
            try:
                corpo = json.loads(e.read() or b"{}")
            except Exception:
                pass
            _invia("Non riesco a sbannare l'utente ({}).".format(escape(corpo.get("description") or str(e.code))), chat_id)

    elif cmd == "/regole":
        pezzi = testo.split()
        args = pezzi[1:]
        if not args:
            _invia(_testo_regole(chat_id, s), chat_id)
        elif len(args) == 1 and args[0].lower() in ("off", "stop", "0", "disattiva"):
            s.setdefault("regole", {})[str(chat_id)] = {
                "attiva": False,
                "video": _regola_chat(chat_id, s)["video"],
                "minuti": _regola_chat(chat_id, s)["minuti"],
            }
            for k in [k for k, v in (s.get("prove_utenti") or {}).items() if str(v.get("chat")) == str(chat_id)]:
                s["prove_utenti"].pop(k, None)
            _invia("✅ Controllo automatico video/minuti disattivato.", chat_id)
        elif len(args) == 2 and args[0].isdigit() and args[1].isdigit():
            n_video = int(args[0])
            n_minuti = int(args[1])
            if n_video == 0 or n_minuti == 0:
                s.setdefault("regole", {})[str(chat_id)] = {
                    "attiva": False,
                    "video": REGOLE_VIDEO_DEFAULT,
                    "minuti": REGOLE_MINUTI_DEFAULT,
                }
                for k in [k for k, v in (s.get("prove_utenti") or {}).items() if str(v.get("chat")) == str(chat_id)]:
                    s["prove_utenti"].pop(k, None)
                _invia("✅ Controllo automatico video/minuti disattivato.", chat_id)
                return
            s.setdefault("regole", {})[str(chat_id)] = {
                "attiva": True,
                "video": n_video,
                "minuti": n_minuti,
            }
            for k, p_val in list((s.get("prove_utenti") or {}).items()):
                if str(p_val.get("chat")) == str(chat_id):
                    p_val["target"] = n_video
                    p_val["minuti"] = n_minuti
                    p_val["scadenza"] = float(p_val.get("inizio") or time.time()) + n_minuti * 60
                    p_val["scadenza_originale"] = p_val["scadenza"]
                    p_val.pop("avviso_pre_ban_scadenza", None)
                    if int(p_val.get("video") or 0) >= n_video:
                        s["prove_utenti"].pop(k, None)
            _invia(
                "✅ Regola impostata: ogni nuovo utente deve inviare almeno <b>{} video</b> entro <b>{} minuti</b> dall'ingresso, altrimenti verrà bannato. Ogni video inviato dà 5 minuti in più, fino a un massimo di 10 minuti extra, e prima del ban arriva un avviso.".format(
                    n_video, n_minuti
                ),
                chat_id,
            )
        else:
            _invia(
                "Uso: <code>/regole 50 30</code> (50 video entro 30 minuti), <code>/regole off</code> per disattivare, oppure <code>/regole</code> per leggere le regole.",
                chat_id,
            )

    elif cmd == "/stato":
        video_unici = sum(1 for k in (s.get("visti") or {}) if str(k).startswith("u:"))
        if not video_unici:
            video_unici = len({
                (v.get("c"), v.get("m"))
                for v in (s.get("visti") or {}).values()
                if isinstance(v, dict) and v.get("m") is not None
            })
        cfg = _regola_chat(chat_id, s)
        in_prova = sum(
            1 for v in (s.get("prove_utenti") or {}).values()
            if str(v.get("chat")) == str(chat_id) and not v.get("completato")
        )
        reg_str = "{} video / {} min".format(cfg["video"], cfg["minuti"]) if cfg["attiva"] else "disattivata"
        _invia(
            "📊 <b>Stato gruppo</b>\n"
            "• Video in memoria: <b>{}</b>\n"
            "• Doppioni cancellati: <b>{}</b>\n"
            "• Regola ingresso: <b>{}</b> (utenti in verifica: <b>{}</b>)".format(
                video_unici, int(s.get("cancellati") or 0), reg_str, in_prova
            ),
            chat_id,
        )

    elif cmd in ("/aiuto", "/help"):
        _invia(
            "<b>Comandi admin del gruppo:</b>\n"
            "/ban — rispondi a un messaggio per bannare l'utente\n"
            "/unban — rispondi a un messaggio (o scrivi /unban ID/@nome) per sbannarlo\n"
            "/regole — mostra le regole (/regole 50 30 per impostare 50 video in 30 min, /regole off per disattivare)\n"
            "/stato — video in memoria e doppioni cancellati\n\n"
            "<b>Automatico:</b>\n"
            "• Cancella i video doppioni\n"
            "• Banna chi non raggiunge i video richiesti nel tempo impostato\n"
            "• Banna chi scrive link o username di gruppi/bot\n"
            "• Rispondendo a un messaggio con @admin segnala agli amministratori\n"
            "• Benvenuto ai nuovi utenti e auto-cancellazione dopo 3 minuti",
            chat_id,
        )


# --------------------------------------------------------------------------
# Ciclo principale
# --------------------------------------------------------------------------

def ciclo(s: dict, secondi: int) -> None:
    fine = (time.time() + secondi) if secondi > 0 else 0.0
    try:
        tg("deleteWebhook", drop_pending_updates="false")
    except Exception:
        pass
    if not s.get("ultimo_update"):
        try:
            ris = tg("getUpdates", offset=-1, limit=1, timeout=0)
            for upd in ris.get("result", []):
                s["ultimo_update"] = upd["update_id"] + 1
            print("arretrato saltato, riparto da update {}".format(s["ultimo_update"]), flush=True)
        except Exception as e:
            print("salto arretrato non riuscito: {}".format(e), flush=True)
    aggiorna_admin(s)
    registra_comandi(s)
    allowed = json.dumps(["message", "edited_message", "my_chat_member"])
    while not _STOP_RICHIESTO and (fine == 0.0 or time.time() < fine):
        adesso = time.time()
        del_vicino = any(
            adesso - float(v.get("t") or 0) >= AUTO_ELIMINA_SEC - 20
            for v in (s.get("da_cancellare_3m") or [])
        )
        prova_vicina = any(
            float(v.get("scadenza") or 0) - adesso <= 20
            for v in (s.get("prove_utenti") or {}).values()
        )
        avviso_vicino = any(
            float(v.get("ultimo_video_ts") or 0) > 0
            and not v.get("avviso_5m_inviato")
            and (float(v.get("ultimo_video_ts") or 0) + AVVISO_VIDEO_SEC - adesso) <= 20
            for v in (s.get("prove_utenti") or {}).values()
        )
        attesa_poll = 2 if (s.get("coda_cancellazioni") or del_vicino or prova_vicina or avviso_vicino) else 20
        try:
            ris = tg(
                "getUpdates",
                offset=s["ultimo_update"] or None,
                timeout=attesa_poll,
                allowed_updates=allowed,
            )
        except Exception as e:
            print("getUpdates: {}".format(e), flush=True)
            time.sleep(5)
            continue
        for upd in ris.get("result", []):
            s["ultimo_update"] = upd["update_id"] + 1
            if upd.get("my_chat_member"):
                try:
                    _gestisci_mio_ruolo(upd["my_chat_member"], s)
                except Exception as e:
                    print("my_chat_member saltato: {}".format(e), flush=True)
                continue
            msg_edit = upd.get("edited_message") or {}
            if msg_edit and not e_arretrato(msg_edit):
                try:
                    annota_chat(msg_edit, s)
                    ricorda_nome(msg_edit, s)
                    controlla_link_e_username(msg_edit, s)
                except Exception as e:
                    print("salto un messaggio modificato: {}".format(e), flush=True)
                continue
            msg = upd.get("message") or {}
            if not msg or e_arretrato(msg):
                continue
            try:
                annota_chat(msg, s)
                ricorda_nome(msg, s)
                programma_servizio(msg, s)
                benvenuto(msg, s)
                gestisci_ingressi_e_uscite_prova(msg, s)
                if not controlla_link_e_username(msg, s):
                    gestisci_segnalazione_admin(msg, s)
                    if gestisci_video(msg, s):
                        conta_video_prova(msg, s)
                comandi(msg, s)
            except Exception as e:
                print("salto un messaggio: {}".format(e), flush=True)
        cancella_scaduti_3m(s)
        controlla_scadenze_prove(s)
        controlla_avvisi_video_5m(s)
        processa_cancellazioni(s)
        salva(s)
        time.sleep(0.5 if s.get("coda_cancellazioni") else 1)
    cancella_scaduti_3m(s)
    controlla_scadenze_prove(s)
    controlla_avvisi_video_5m(s)
    processa_cancellazioni(s)


def _gestisci_stop(_sig, _frame) -> None:
    global _STOP_RICHIESTO
    _STOP_RICHIESTO = True


def main(argv: list[str]) -> int:
    signal.signal(signal.SIGTERM, _gestisci_stop)
    p = argparse.ArgumentParser(description="Anti-doppioni e moderazione per gruppi Telegram")
    p.add_argument("--loop", action="store_true", help="ascolta e modera (continuo fuori da GitHub Actions)")
    p.add_argument("--stato", action="store_true", help="riepilogo")
    p.add_argument("--pulisci", action="store_true", help="azzera tutta la memoria")
    a = p.parse_args(argv)

    if a.pulisci:
        s = _stato_vuoto()
        salva(s)
        print("memoria azzerata")
        return 0

    s = carica()
    if a.stato:
        video_unici = sum(1 for k in (s.get("visti") or {}) if str(k).startswith("u:"))
        print("doppioni cancellati: {}".format(s.get("cancellati", 0)))
        print("video in memoria: {}".format(video_unici))
        return 0

    if a.loop and not os.environ.get("GITHUB_ACTIONS") and not os.environ.get("SECONDI_ASCOLTO"):
        durata = 0
    else:
        # Temporaneo 2027-01-01 su richiesta del proprietario: sessione da
        # 1 minuto per verificare subito uscita/reset; da rimuovere dopo.
        durata = min(SECONDI_ASCOLTO, 60)
    try:
        ciclo(s, durata)
    except KeyboardInterrupt:
        pass
    salva(s)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
