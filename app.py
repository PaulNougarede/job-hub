"""Hub de candidatures — API FastAPI + board statique.

Lancement : ./.venv/bin/uvicorn app:app --host <tailscale-ip> --port 8765
(ou ./start.sh). Aucune authentification applicative : le service n'écoute QUE
sur l'interface Tailscale, donc seul le tailnet y accède.
"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
from pathlib import Path

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import config
import db
import files as docfiles
import ftdemarches
import ingest
import linkhunt
import liveness
import worker

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
CV_OUTPUT = config.CV_OUTPUT_DIR
CV_MASTER = config.CV_MASTER_DIR
INBOX = config.INBOX_PATH


class OfferIn(BaseModel):
    title: str = Field(min_length=2)
    company: str | None = None
    url: str | None = None
    location: str | None = None
    contract: str | None = None
    description: str | None = None
    score: int | None = None
    matched: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    source: str = "manual"


class TailorIn(BaseModel):
    """Documents demandés depuis le menu « Adapter »."""
    cv: bool = True
    letter: bool = True
    research: bool = False


class OfferPatch(BaseModel):
    status: str | None = None
    notes: str | None = None
    title: str | None = None
    company: str | None = None
    location: str | None = None
    contract: str | None = None
    score: int | None = None
    follow_up_at: str | None = None
    matched: list[str] | None = None
    gaps: list[str] | None = None
    description: str | None = None
    apply_url: str | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    ingest.ingest_inbox()
    worker.start()
    linkhunt.start()
    ftdemarches.start()
    threading.Thread(target=_watch_inbox, name="inbox-watch", daemon=True).start()
    try:
        yield
    finally:
        _watch_stop.set()
        worker.stop()
        linkhunt.stop()
        ftdemarches.stop()


app = FastAPI(title="Job Hub", docs_url=None, redoc_url=None, lifespan=lifespan)
class NoCacheStatic(StaticFiles):
    """Le navigateur revalide (ETag) au lieu de garder un app.js périmé.

    Sans cet en-tête, un déploiement laissait la page tourner sur l'ancien
    JavaScript : les changements d'interface n'apparaissaient qu'après un
    vidage de cache manuel.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"
        return response


app.mount("/static", NoCacheStatic(directory=str(STATIC)), name="static")

_watch_stop = threading.Event()


def _company_dirs(name: str) -> list[Path]:
    """Dossiers de candidature déjà produits pour cette entreprise, récents d'abord."""
    slug = worker._slug(name or "", 24)
    if not slug or not CV_OUTPUT.exists():
        return []
    return sorted((d for d in CV_OUTPUT.iterdir() if d.is_dir() and slug in d.name),
                  key=lambda d: d.stat().st_mtime, reverse=True)


def research_source(offer: dict, run: dict | None) -> Path | None:
    """Recherche d'entreprise déjà écrite, pour cette offre ou cette société."""
    cands = []
    if run and run.get("output_dir"):
        cands.append(Path(run["output_dir"]))
    cands += _company_dirs(offer.get("company") or "")
    for d in cands:
        if (d / "company_research.md").exists():
            return d
    return None


def offer_research(offer: dict, run: dict | None) -> dict:
    """Recherche affichée sur la fiche : celle du run, sinon celle de l'entreprise.

    Une recherche d'entreprise vaut pour toutes ses offres : si celle-ci n'a pas
    encore de run, on affiche le dossier écrit pour une autre offre de la même
    société, en le disant. C'est la même règle que le menu (qui ne repropose pas
    la recherche), appliquée à l'affichage.
    """
    src = research_source(offer, run)
    if not src:
        # Pas de company_research.md sur disque : le résumé du manifest reste la
        # seule trace (candidatures produites avant ce fichier).
        summary = docfiles.read_research(
            run.get("output_dir") if run else None,
            run.get("manifest") if run else None, CV_OUTPUT)
        return {"research": summary, "research_from": None}
    own = str(run.get("output_dir")) if run and run.get("output_dir") else None
    borrowed = str(src) != own
    manifest = None
    if borrowed:
        try:
            manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = None
    else:
        manifest = run.get("manifest") if run else None
    return {
        "research": docfiles.read_research(src, manifest, CV_OUTPUT),
        "research_from": {"dir": src.name, "borrowed": borrowed},
    }


def tailor_options(offer: dict, run: dict | None) -> dict:
    """Entrées du menu « Adapter » et état des documents déjà produits.

    Règles : une recherche d'entreprise ne se refait pas si elle existe déjà.
    Une lettre peut s'écrire sans recherche (Paul le demande explicitement), et
    la recherche peut être commandée seule ou avec la lettre, sans le CV. D'où :
      * recherche absente -> CV seul, LM seul (sans recherche), CV + LM (avec
        recherche), recherche seule, recherche + LM
      * recherche présente -> CV seul, LM seul, CV + LM ; la recherche n'est
        plus proposée, ni seule ni avec la lettre.
    """
    files = {}
    if run and run.get("files"):
        try:
            files = json.loads(run["files"]) if isinstance(run["files"], str) else run["files"]
        except ValueError:
            files = {}
    research = research_source(offer, run)
    options = [
        {"key": "cv", "label": "CV seul", "cv": True, "letter": False, "research": False},
        {"key": "lm", "label": "LM seul" if research else "LM seul (sans recherche)",
         "cv": False, "letter": True, "research": False},
        {"key": "both", "label": "CV + LM" if research else "CV + LM (avec recherche)",
         "cv": True, "letter": True, "research": not research},
    ]
    if not research:
        options += [
            {"key": "research", "label": "Recherche seule", "cv": False,
             "letter": False, "research": True},
            {"key": "research_lm", "label": "Recherche + LM", "cv": False,
             "letter": True, "research": True},
        ]
    return {
        "options": options,
        "research_done": bool(research),
        "research_dir": research.name if research else None,
        "has_cv": bool(files.get("cv_pdf") or files.get("cv_docx")),
        "has_lm": bool(files.get("lm_pdf") or files.get("lm_docx")),
    }


def _stats(offers: list[dict]) -> dict:
    by = {s: 0 for s in db.STATUSES}
    for o in offers:
        by[o["status"]] = by.get(o["status"], 0) + 1
    active = sum(by[s] for s in ("applied", "interview", "offer"))
    return {
        "total": len(offers),
        "by_status": by,
        "active": active,
        "ready": sum(1 for o in offers if (o.get("run") or {}).get("state") == "done"),
    }


def _board():
    with db.conn() as c:
        rows = c.execute(
            "SELECT * FROM offers ORDER BY (score IS NULL), score DESC, found_at DESC"
        ).fetchall()
        offers = []
        for r in rows:
            run = db.latest_run(c, r["id"])
            item = db.row_to_offer(r, run)
            item["tailor"] = tailor_options(dict(r), dict(run) if run else None)
            offers.append(item)
    return {"offers": offers, "stats": _stats(offers)}


def _watch_inbox() -> None:
    """Ingestion continue : le cron écrit inbox.jsonl, le board se met à jour seul."""
    last = 0.0
    while not _watch_stop.is_set():
        try:
            if INBOX.exists():
                m = INBOX.stat().st_mtime
                if m > last:
                    ingest.ingest_inbox()
                    last = m  # seulement après succès : une erreur sera réessayée
        except Exception as e:
            print(f"[ingest] {type(e).__name__}: {e}", flush=True)
        _watch_stop.wait(20)


@app.get("/", response_class=HTMLResponse)
def index():
    """Sert la page en versionnant les assets par leur mtime : sans ça le
    navigateur garde l'ancien CSS/JS après une modif."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for f in ("style.css", "app.js"):
        try:
            v = int((STATIC / f).stat().st_mtime)
        except OSError:
            v = 0
        html = html.replace(f'/static/{f}"', f'/static/{f}?v={v}"')
    return html


@app.get("/api/health")
def health():
    """Sonde de vie : ne divulgue aucun chemin absolu du serveur."""
    return {
        "ok": True,
        "db": db.DB_PATH.name,
        "db_ready": db.DB_PATH.exists(),
        "cv_output_ready": CV_OUTPUT.is_dir(),
        "reference_cv_ready": CV_MASTER.is_dir(),
    }


@app.get("/api/board")
def board():
    return _board()


@app.get("/api/offers/{oid}")
def get_offer(oid: int):
    with db.conn() as c:
        r = c.execute("SELECT * FROM offers WHERE id = ?", (oid,)).fetchone()
        if not r:
            raise HTTPException(404, "offre inconnue")
        events = [dict(e) for e in c.execute(
            "SELECT * FROM events WHERE offer_id = ? ORDER BY id DESC LIMIT 40", (oid,)
        ).fetchall()]
        run = db.latest_run(c, oid)
    out = db.row_to_offer(r, run)
    out["tailor"] = tailor_options(dict(r), dict(run) if run else None)
    out["events"] = events
    day = (out.get("applied_at") or out.get("found_at") or "")[:10]
    if run:
        out["documents"] = docfiles.documents(
            run["output_dir"], run["files"], out.get("company"), day, CV_OUTPUT
        )
    else:
        out["documents"] = []
    out.update(offer_research(dict(r), dict(run) if run else None))
    return out


@app.get("/api/offers/{oid}/doc/{kind}")
def offer_document(oid: int, kind: str, inline: bool = False):
    """Télécharge le PDF/DOCX d'un run sous un nom lisible (CV_Acme_2026-10-30.pdf).

    `inline=true` sert l'aperçu dans le navigateur au lieu du téléchargement.
    """
    with db.conn() as c:
        r = c.execute("SELECT * FROM offers WHERE id = ?", (oid,)).fetchone()
        if not r:
            raise HTTPException(404, "offre inconnue")
        run = db.latest_run(c, oid)
    if not run or not run.get("output_dir"):
        raise HTTPException(404, "aucun document pour cette offre")
    target = docfiles.resolve_doc(run["output_dir"], run["files"], kind, CV_OUTPUT)
    if not target:
        raise HTTPException(404, "document inconnu")
    day = (r["applied_at"] or r["found_at"] or "")[:10]
    name = docfiles.doc_filename(kind, r["company"], day)
    if not inline:
        return FileResponse(target, filename=name)
    return FileResponse(
        target, media_type="application/pdf" if name.endswith(".pdf") else None,
        headers={"Content-Disposition": f'inline; filename="{name}"'},
    )


@app.get("/api/reference-cv")
def reference_cv():
    """CV de référence (version longue) : formats présents dans master/out/."""
    docs = docfiles.reference_docs(CV_MASTER)
    return {"files": docs, "total": len(docs)}


@app.get("/api/reference-cv/{kind}")
def reference_cv_file(kind: str, inline: bool = False):
    """Télécharge le CV de référence sous son vrai nom (CV_Paul_..._detail_FR.pdf).

    Distinct de /api/offers/<id>/doc/<kind> : ce document n'appartient à aucune
    candidature, il est servi depuis `CV_MASTER_DIR` avec le même garde-fou.
    """
    target = docfiles.reference_doc(CV_MASTER, kind)
    if not target:
        raise HTTPException(404, "CV de référence introuvable")
    if not inline:
        return FileResponse(target, filename=target.name)
    media = "application/pdf" if target.suffix.lower() == ".pdf" else None
    return FileResponse(
        target, media_type=media,
        headers={"Content-Disposition": f'inline; filename="{target.name}"'},
    )


@app.post("/api/offers")
def create_offer(payload: OfferIn):
    try:
        oid, created = db.upsert_offer(payload.model_dump(), respect_dismissed=False)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if oid is None:
        return {"id": None, "created": False, "dismissed": True}
    return {"id": oid, "created": created}


@app.patch("/api/offers/{oid}")
def patch_offer(oid: int, payload: OfferPatch):
    data = {k: v for k, v in payload.model_dump(exclude_unset=True).items()}
    had_apply = "apply_url" in data
    apply_raw = data.pop("apply_url", None)
    prev_status = None
    with db.conn() as c:
        r = c.execute("SELECT * FROM offers WHERE id = ?", (oid,)).fetchone()
        if not r:
            raise HTTPException(404, "offre inconnue")
        prev_status = r["status"]
        status = data.pop("status", None)
        if data:
            sets = []
            vals = []
            for k, v in data.items():
                sets.append(f"{k} = ?")
                vals.append(json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v)
            sets.append("updated_at = ?")
            vals.extend([db.now(), oid])
            c.execute(f"UPDATE offers SET {', '.join(sets)} WHERE id = ?", vals)
        if had_apply:
            url = linkhunt.clean_url(apply_raw)
            if url:
                db.set_apply(c, oid, "manual", url=url, kind="manual", confidence="high",
                             note="lien saisi à la main")
            else:
                db.set_apply(c, oid, "idle")
        if status:
            db.set_status(c, oid, status)
    # Garder une offre = le moment où le lien de candidature devient utile.
    # La recherche est un confort : son échec ne doit jamais faire échouer le PATCH.
    if status == "shortlist" and prev_status != "shortlist":
        try:
            linkhunt.enqueue(oid)
        except Exception as e:  # pragma: no cover
            print(f"[linkhunt] enqueue {oid}: {type(e).__name__}: {e}", flush=True)
    # Passer une offre en « postulé » est le signal qui déclenche les démarches
    # France Travail. Rien n'est écrit avant un « go » explicite sur Telegram.
    if status == "applied" and prev_status != "applied":
        try:
            ftdemarches.enqueue(oid)
        except Exception as e:  # pragma: no cover
            print(f"[ft] enqueue {oid}: {type(e).__name__}: {e}", flush=True)
    return {"ok": True}


@app.post("/api/offers/{oid}/apply-link")
def hunt_apply_link(oid: int):
    """Relance la recherche du lien de candidature (bouton « retrouver le lien »)."""
    try:
        state = linkhunt.enqueue(oid, force=True)
    except KeyError:
        raise HTTPException(404, "offre inconnue")
    return {"ok": True, "apply_state": state}


@app.post("/api/offers/{oid}/ft-demarches")
def create_ft_demarches(oid: int):
    """Relance la création des démarches France Travail (après un refus, une
    expiration ou un échec). Demande de nouveau l'accord sur Telegram."""
    try:
        state = ftdemarches.enqueue(oid, force=True)
    except KeyError:
        raise HTTPException(404, "offre inconnue")
    return {"ok": True, "ft_state": state}


@app.delete("/api/offers/{oid}")
def delete_offer(oid: int):
    """Supprime la carte ET retient l'URL : sans ça, le prochain import la
    recrée et elle réapparaît dans « Nouvelles offres »."""
    try:
        dismissed = db.delete_offer(oid)
    except KeyError:
        raise HTTPException(404, "offre inconnue")
    return {"ok": True, "dismissed": dismissed}


def tailor_flags(want, research: Path | None) -> tuple[bool, bool, bool]:
    """Valide le choix du menu et renvoie (cv, lettre, recherche) du run.

    Une lettre seule est permise sans recherche : Paul l'a demandée, l'agent
    écrit alors depuis l'annonce. Ce qui reste interdit, c'est de refaire une
    recherche d'entreprise qui existe déjà.
    """
    cv, letter, want_research = bool(want.cv), bool(want.letter), bool(want.research)
    if not (cv or letter or want_research):
        raise HTTPException(400, "choisis au moins le CV, la lettre ou la recherche")
    if want_research and research:
        raise HTTPException(400, "la recherche de cette entreprise existe déjà : "
                                 "elle n'est pas refaite")
    return cv, letter, want_research


@app.post("/api/offers/{oid}/tailor")
def tailor(oid: int, payload: TailorIn | None = None):
    """Lance un run pour les documents choisis dans le menu.

    Sans corps de requête, on retombe sur le comportement historique (CV et
    lettre, recherche par l'agent) pour ne pas casser les appels existants.
    """
    want = payload or TailorIn()
    with db.conn() as c:
        r = c.execute("SELECT * FROM offers WHERE id = ?", (oid,)).fetchone()
        if not r:
            raise HTTPException(404, "offre inconnue")
        run = db.latest_run(c, oid)
    offer = dict(r)
    research = research_source(offer, dict(run) if run else None)
    flags = tailor_flags(want, research)
    rid = worker.enqueue(oid, with_cv=flags[0], with_letter=flags[1],
                         with_research=flags[2])
    return {"run_id": rid, "cv": want.cv, "letter": want.letter,
            "research": want.research}


@app.get("/api/runs/{rid}/log")
def run_log(rid: int, lines: int = 60):
    """Dernières lignes du log d'un run (`lines` borné : la réponse lit un fichier)."""
    lines = max(1, min(lines, 500))
    with db.conn() as c:
        r = c.execute("SELECT * FROM runs WHERE id = ?", (rid,)).fetchone()
        if not r:
            raise HTTPException(404, "run inconnu")
    p = Path(r["log_path"]) if r["log_path"] else None
    if not p or not p.exists():
        return {"lines": [], "state": r["state"]}
    txt = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"lines": txt[-lines:], "state": r["state"], "total": len(txt)}


@app.get("/api/sites")
def sites():
    """Job boards à ouvrir à la main (éditable dans data/sites.json)."""
    p = ROOT / "data" / "sites.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


@app.post("/api/ingest")
def do_ingest():
    return ingest.ingest_inbox()


# Colonnes dont les annonces sont sondées : une offre encore à postuler (ou
# fraîche) qui ne répond plus fait perdre du temps ; une fois la candidature
# envoyée, une annonce close n'a plus d'importance.
CHECKABLE = ("new", "shortlist")


@app.post("/api/offers/check-alive")
def check_alive(status: str = "new"):
    """Vérifie en tâche de fond que les offres de ces colonnes répondent encore.

    Pour les nouvelles offres, relit d'abord l'inbox (le bouton « Rafraîchir +
    vérifier »). Ne bloque pas : les cartes se mettent à jour au fil de l'eau.
    """
    if status not in CHECKABLE:
        raise HTTPException(400, f"statut non vérifiable: {status}")
    stats = (ingest.ingest_inbox() or {}) if status == "new" else {}
    job = liveness.enqueue_check(status)
    return {
        "status": status,
        "ingested": int(stats.get("created", 0)),
        "queued": job["queued"],
        "running": job["running"],
        "started_at": job.get("started_at"),
    }


@app.get("/files/{path:path}")
def files(path: str):
    target = (CV_OUTPUT / path).resolve()
    if not target.is_relative_to(CV_OUTPUT) or not target.is_file():
        raise HTTPException(404, "fichier inconnu")
    return FileResponse(target, filename=target.name)


def _redact(text: str) -> str:
    """Retire le chemin du foyer des messages renvoyés au client."""
    home = str(Path.home())
    return text.replace(home, "~") if home and home != "/" else text


@app.exception_handler(Exception)
async def _err(request: Request, exc: Exception):
    # Trace complète côté serveur (journal systemd), message expurgé côté client.
    traceback.print_exc()
    return JSONResponse(
        {"error": _redact(f"{type(exc).__name__}: {exc}")}, status_code=500
    )
