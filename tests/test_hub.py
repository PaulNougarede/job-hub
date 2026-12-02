"""Tests du hub : ingestion, dédoublonnage, statuts, chemins de fichiers.

    ./.venv/bin/python tests/test_hub.py     # ou python3 -m pytest tests/
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Une base jetable AVANT d'importer db (DB_PATH lu à l'import).
tmp = tempfile.mkdtemp(prefix="hubtest_")
os.environ["HUB_DB"] = str(Path(tmp) / "test.db")
# Même précaution pour les sorties : un test qui écrit ne doit jamais toucher
# les vrais logs/, data/prompts/ ou le dossier output/ de cv-tailor.
os.environ["HUB_LOG_DIR"] = str(Path(tmp) / "logs")
os.environ["HUB_PROMPT_DIR"] = str(Path(tmp) / "prompts")
os.environ["CV_OUTPUT_DIR"] = str(Path(tmp) / "output")
# Le CV de référence ne doit pas être lu depuis le vrai master/out/ pendant les tests.
os.environ["CV_MASTER_DIR"] = str(Path(tmp) / "master_out")

import config  # noqa: E402
import db  # noqa: E402
import ingest  # noqa: E402
import worker  # noqa: E402

PASS = 0


def check(cond, label):
    global PASS
    if not cond:
        raise AssertionError(label)
    PASS += 1
    print(f"ok  {label}")


def test_schema():
    db.init_db()
    with db.conn() as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    check({"offers", "runs", "events"} <= tables, "schéma créé")


def test_norm_variants():
    a = ingest._norm({"link": "http://x", "poste": "Data Scientist", "entreprise": "ACME",
                      "match": "82/100", "skills": "Python, RAG", "missing": "Airflow"})
    check(a["url"] == "http://x" and a["title"] == "Data Scientist" and a["score"] == 82,
          "variantes de champs reconnues")
    check(a["matched"] == ["Python", "RAG"] and a["gaps"] == ["Airflow"],
          "listes séparées par des virgules")


def test_upsert_dedup():
    oid, created = db.upsert_offer({"url": "http://job/1", "title": "Data Scientist",
                                    "company": "ACME", "score": 70, "matched": ["Python"]})
    check(created, "première insertion")
    oid2, created2 = db.upsert_offer({"url": "http://job/1", "title": "Data Scientist",
                                      "company": "ACME", "description": "texte complet"})
    check(not created2 and oid2 == oid, "même URL = même carte")
    with db.conn() as c:
        row = c.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
    check(row["description"] == "texte complet", "les trous sont complétés")
    check(row["score"] == 70, "une valeur existante n'est pas écrasée")


def test_status_flow():
    with db.conn() as c:
        row = c.execute("SELECT id FROM offers LIMIT 1").fetchone()
        oid = row["id"]
        db.set_status(c, oid, "shortlist")
        db.set_status(c, oid, "applied")
        r = c.execute("SELECT status, applied_at FROM offers WHERE id=?", (oid,)).fetchone()
        ev = c.execute("SELECT COUNT(*) FROM events WHERE offer_id=?", (oid,)).fetchone()[0]
    check(r["status"] == "applied" and r["applied_at"], "statut + date de candidature")
    check(ev >= 3, "chaque transition laisse un événement")
    try:
        with db.conn() as c:
            db.set_status(c, oid, "nimportequoi")
        raise AssertionError("statut inconnu accepté")
    except ValueError:
        check(True, "statut inconnu refusé")


def test_inbox_ingest():
    inbox = Path(tmp) / "inbox.jsonl"
    rows = [
        {"url": "http://job/2", "title": "ML Engineer", "company": "Beta", "score": 75,
         "matched": ["PyTorch"], "gaps": [], "description": "d", "source": "adzuna"},
        {"title": "sans url", "company": "Gamma"},          # accepté (offre manuelle)
        {"url": "http://job/2", "title": "ML Engineer"},     # doublon
        {"ceci": "n'est pas une offre"},                     # ignoré (pas de titre)
        "ligne cassée",
    ]
    inbox.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    old = ingest.INBOX
    ingest.INBOX = inbox
    try:
        stats = ingest.ingest_inbox()
    finally:
        ingest.INBOX = old
    check(stats["created"] == 2 and stats["errors"] == 1, f"comptage inbox: {stats}")
    check(stats["read"] == 4, "les lignes non-JSON sont ignorées sans casser")


def _offer(**kw) -> dict:
    base = {"id": 1, "title": "Data Scientist", "company": "Acme",
            "location": "Paris", "contract": "CDI", "url": "https://x.test/1",
            "score": 80, "matched": [], "gaps": [], "description": "x" * 400}
    base.update(kw)
    return base


def test_tailor_menu_rules():
    """Menu : la recherche n'apparaît que si elle n'a jamais été faite."""
    from app import tailor_options
    offer = _offer()
    fresh = tailor_options(offer, None)
    keys = [o["key"] for o in fresh["options"]]
    check(not fresh["research_done"], "menu : recherche absente au départ")
    check(keys == ["cv", "lm", "both", "research", "research_lm"],
          f"menu sans recherche : {keys}")
    labels = {o["key"]: o["label"] for o in fresh["options"]}
    check(labels["lm"] == "LM seul (sans recherche)", f"menu : LM seul nommé ({labels['lm']})")
    check(labels["research_lm"] == "Recherche + LM", "menu : recherche + LM proposée")
    lm = next(o for o in fresh["options"] if o["key"] == "lm")
    check((lm["cv"], lm["letter"], lm["research"]) == (False, True, False),
          "menu : LM seul ne produit ni CV ni recherche")
    rl = next(o for o in fresh["options"] if o["key"] == "research_lm")
    check((rl["cv"], rl["letter"], rl["research"]) == (False, True, True),
          "menu : recherche + LM ne produit pas de CV")

    out = Path(config.CV_OUTPUT_DIR) / "2026-12-01_acme_data-scientist"
    out.mkdir(parents=True, exist_ok=True)
    (out / "company_research.md").write_text("Acme fait des choses.", encoding="utf-8")
    done = tailor_options(offer, {"output_dir": str(out), "files": "{}"})
    keys = [o["key"] for o in done["options"]]
    check(done["research_done"], "menu : recherche détectée")
    check(keys == ["cv", "lm", "both"], f"menu avec recherche : {keys}")
    labels = {o["key"]: o["label"] for o in done["options"]}
    check(labels["lm"] == "LM seul", f"menu avec recherche : LM seul ({labels['lm']})")
    check(not any(o["key"] == "research_lm" for o in done["options"]),
          "menu : pas de recherche + LM quand la recherche existe")
    check(not any(o["research"] for o in done["options"]),
          "menu : recherche plus proposée quand elle existe")
    check(done["research_dir"] == out.name, "menu : dossier de recherche nommé")


def test_tailor_flags_rules():
    """Le serveur accepte LM seul sans recherche, refuse de refaire la recherche."""
    from fastapi import HTTPException
    from app import tailor_flags

    class Want:
        def __init__(self, cv, letter, research):
            self.cv, self.letter, self.research = cv, letter, research

    check(tailor_flags(Want(False, True, False), None) == (False, True, False),
          "LM seul sans recherche accepté")
    check(tailor_flags(Want(False, True, True), None) == (False, True, True),
          "recherche + LM accepté")
    check(tailor_flags(Want(False, False, True), None) == (False, False, True),
          "recherche seule acceptée")
    try:
        tailor_flags(Want(False, False, False), None)
        check("rien choisi refusé", False)
    except HTTPException:
        check("rien choisi refusé", True)
    try:
        tailor_flags(Want(False, True, True), Path("/tmp/research"))
        check("recherche déjà faite refusée", False)
    except HTTPException:
        check("recherche déjà faite refusée", True)


def test_enqueue_documents():
    """Le choix de documents est stocké sur le run, et corrigeable avant départ."""
    db.init_db()
    with db.conn() as c:
        cur = c.execute(
            "INSERT INTO offers (title, company, status, found_at, created_at, updated_at) "
            "VALUES ('Data Scientist', 'Acme', 'new', ?, ?, ?)",
            (db.now(), db.now(), db.now()))
        oid = int(cur.lastrowid)
    rid = worker.enqueue(oid, with_cv=True, with_letter=False, with_research=False)
    with db.conn() as c:
        row = c.execute("SELECT * FROM runs WHERE id = ?", (rid,)).fetchone()
    check((row["with_cv"], row["with_letter"], row["with_research"]) == (1, 0, 0),
          "run : CV seul enregistré")
    rid2 = worker.enqueue(oid, with_cv=False, with_letter=True, with_research=True)
    with db.conn() as c:
        row = c.execute("SELECT * FROM runs WHERE id = ?", (rid2,)).fetchone()
    check(rid2 == rid, "run en attente réutilisé")
    check((row["with_cv"], row["with_letter"], row["with_research"]) == (0, 1, 1),
          "run en attente : documents corrigés avant démarrage")


def test_prompt_states_documents():
    """Le prompt dit quoi produire et si la recherche est à faire ou à réutiliser."""
    offer = _offer()
    cv_only, _ = worker.build_prompt(offer, with_cv=True, with_letter=False,
                                     with_research=False)
    check("Documents à produire : le CV adapté" in cv_only, "prompt : CV seul")
    check("lettre de motivation" not in cv_only.split("Contraintes")[1],
          "prompt : pas de lettre quand elle n'est pas demandée")
    check("non demandée pour ce run" in cv_only, "prompt : recherche explicitement sautée")

    reuse, _ = worker.build_prompt(offer, with_cv=False, with_letter=True,
                                   with_research=False, reuse_dir="/tmp/x")
    check("déjà faite" in reuse and "/tmp/x" in reuse, "prompt : recherche réutilisée")

    fresh, _ = worker.build_prompt(offer, with_cv=True, with_letter=True,
                                   with_research=True)
    check("à faire maintenant" in fresh, "prompt : recherche demandée")


def test_cv_title():
    check(worker.cv_title("Data Scientist Junior (H/F)") == "Data Scientist Junior",
          "titre de CV : H/F retiré")
    check(worker.cv_title("AI Engineer – LLM & Agents IA F/H - CDI") == "AI Engineer",
          "titre de CV : suffixe d'annonce retiré")
    check(worker.cv_title("Consultant·e Data et AI Engineer – Nantes") == "Consultant Data et AI Engineer",
          "titre de CV : ville retirée, ·e neutralisé")
    check(len(worker.cv_title("Ingénieur·e de Recherche en IA et Data Science pour la R&D et l'Industrie"))
          <= worker.TITLE_MAX, "titre de CV : titre long ramené à un rôle")
    check(worker.cv_title("Data Engineer") == "Data Engineer", "titre de CV inchangé")


def test_clone_requires_cv_only():
    """Le clone déterministe ne se lance jamais pour une lettre ou une recherche."""
    offer = _offer()
    out = Path(config.CV_OUTPUT_DIR) / "clone_refuse"
    log = Path(config.LOG_DIR) / "clone_refuse.log"
    Path(config.LOG_DIR).mkdir(parents=True, exist_ok=True)
    done, why = worker.try_deterministic(offer, 9001, out, log,
                                         with_cv=True, with_letter=True, with_research=False)
    check(done is False and "agent" in why, "clone refusé quand une lettre est demandée")
    done, why = worker.try_deterministic(offer, 9002, out, log,
                                         with_cv=True, with_letter=False, with_research=True)
    check(done is False and "agent" in why, "clone refusé quand la recherche est demandée")


def test_clone_builds_when_no_gap():
    """Bout en bout : offre sans trou -> CV reconstruit sans agent, une page."""
    if not worker.PICK_PARENT.exists():
        print("skip clone end-to-end : pick_parent.py absent (CI)")
        return
    offers = Path(config.CV_TAILOR_DIR) / "offers"
    sample = offers / "2026-10-22_metroscope_data-scientist-software-engineer.txt"
    if not sample.exists():
        print("skip clone end-to-end : offre de référence absente")
        return
    offer = _offer(title="Data Scientist Software Engineer", company="Metroscope",
                   description=sample.read_text(encoding="utf-8"))
    out = Path(config.CV_OUTPUT_DIR) / "clone_ok"
    log = Path(config.LOG_DIR) / "clone_ok.log"
    done, why = worker.try_deterministic(offer, 9003, out, log,
                                         with_cv=True, with_letter=False,
                                         with_research=False)
    check(done, f"clone réussi ({why[:160]})")
    check((out / "cv_fr.pdf").exists(), "clone : PDF écrit")
    log_txt = log.read_text(encoding="utf-8") if log.exists() else ""
    check("reconstruction déterministe" in log_txt, "clone : journal écrit")
    # On nettoie : un manifest laissé dans CV_OUTPUT serait repris par les tests
    # de reprise (le scan de _find_manifest regarde tout dossier récent).
    import shutil
    shutil.rmtree(out, ignore_errors=True)


def test_run_one_uses_clone_without_agent():
    """_run_one doit clôturer en `done` sans lancer l'agent quand le clone suffit."""
    if not worker.PICK_PARENT.exists():
        print("skip run_one clone : pick_parent.py absent (CI)")
        return
    offers = Path(config.CV_TAILOR_DIR) / "offers"
    sample = offers / "2026-10-22_metroscope_data-scientist-software-engineer.txt"
    if not sample.exists():
        print("skip run_one clone : offre de référence absente")
        return
    oid, _ = db.upsert_offer({
        "url": "http://job/clone-run-one", "title": "Data Scientist Software Engineer",
        "company": "Metroscope", "description": sample.read_text(encoding="utf-8"),
    })
    with db.conn() as c:
        rid = c.execute(
            "INSERT INTO runs (offer_id, state, created_at, with_cv, with_letter, with_research) "
            "VALUES (?, 'queued', ?, 1, 0, 0)", (oid, db.now())).lastrowid
        row = dict(c.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
    original = worker.build_command
    worker.build_command = lambda p: (_ for _ in ()).throw(RuntimeError("agent lancé"))
    try:
        worker._run_one(row)
    finally:
        worker.build_command = original
    with db.conn() as c:
        run = dict(c.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
    check(run["state"] == "done", f"run cloné terminé sans agent ({run['state']}, {run.get('error')})")
    files = json.loads(run["files"] or "{}")
    check("cv_pdf" in files, f"run cloné : PDF attaché ({sorted(files)})")
    with db.conn() as c:
        kinds = [e["kind"] for e in c.execute(
            "SELECT kind FROM events WHERE offer_id=? ORDER BY id DESC", (oid,))]
    check("tailor_clone" in kinds, f"journal : mode reconstruction tracé ({kinds[:4]})")
    import shutil
    if run.get("output_dir"):
        shutil.rmtree(run["output_dir"], ignore_errors=True)


def test_research_shown_for_another_offer_of_same_company():
    """La recherche d'une entreprise s'affiche sur toutes ses offres, pas seulement la sienne."""
    from app import offer_research
    out = Path(config.CV_OUTPUT_DIR) / "2026-11-16_gamma_ai-strategy"
    out.mkdir(parents=True, exist_ok=True)
    (out / "company_research.md").write_text("# Gamma\n\nConseil en data.", encoding="utf-8")

    shown = offer_research({"company": "Gamma", "title": "Data Scientist"}, None)
    check(shown["research"] and "Conseil en data" in shown["research"]["markdown"],
          "recherche affichée pour une offre sans run")
    check(shown["research_from"]["borrowed"] is True, "recherche signalée comme reprise")
    check(shown["research_from"]["dir"] == out.name, "dossier de reprise nommé")

    shown = offer_research({"company": "Gamma", "title": "Data Scientist"},
                           {"output_dir": str(out), "manifest": {}})
    check(shown["research_from"]["borrowed"] is False,
          "recherche du run courant : pas marquée reprise")

    none = offer_research({"company": "Delta Inconnue", "title": "X"}, None)
    check(none["research"] is None and none["research_from"] is None,
          "aucune recherche : rien affiché")
    import shutil
    shutil.rmtree(out, ignore_errors=True)


def test_reference_cv_one_page_variant():
    """Le menu propose le CV détaillé ET le CV complet d'une page."""
    import files as docfiles
    root = Path(config.CV_MASTER_DIR) / "ref_variants"
    root.mkdir(parents=True, exist_ok=True)
    for name in ("CV_detail_FR.pdf", "CV_detail_FR.docx",
                 "CV_1page_FR.pdf", "CV_1page_FR.docx",
                 "CV_1page_EN.pdf", "CV_1page_EN.docx"):
        (root / name).write_bytes(b"%PDF-1.4 test")
    check(docfiles.reference_doc(root, "cv_pdf").name == "CV_detail_FR.pdf",
          "cv_pdf reste le CV détaillé")
    check(docfiles.reference_doc(root, "cv1_pdf").name == "CV_1page_FR.pdf",
          "cv1_pdf est le CV d'une page")
    check(docfiles.reference_doc(root, "cv1_docx").name == "CV_1page_FR.docx",
          "cv1_docx est le CV d'une page")
    check(docfiles.reference_doc(root, "cv1e_pdf").name == "CV_1page_EN.pdf",
          "cv1e_pdf est le CV anglais d'une page")
    check(docfiles.reference_doc(root, "cv1_pdf").name == "CV_1page_FR.pdf",
          "le CV français n'attrape pas l'anglais")
    kinds = [d["kind"] for d in docfiles.reference_docs(root)]
    check(kinds == ["cv_pdf", "cv_docx", "cv1_pdf", "cv1_docx", "cv1e_pdf", "cv1e_docx"],
          f"les six entrées sont proposées ({kinds})")
    check(all(d.get("label") for d in docfiles.reference_docs(root)),
          "chaque entrée porte un libellé")
    import shutil
    shutil.rmtree(root, ignore_errors=True)


def test_static_assets_revalidate():
    """Sans no-cache, un déploiement laisse le navigateur sur l'ancien app.js."""
    try:
        from fastapi.testclient import TestClient
    except (ImportError, RuntimeError):  # httpx absent : contrôle en prod
        print("skip no-cache : TestClient indisponible")
        return
    client = TestClient(app.app)
    res = client.get("/static/app.js")
    check(res.status_code == 200, "app.js servi")
    check(res.headers.get("cache-control") == "no-cache",
          "app.js revalidé à chaque chargement")


def test_tombstone():
    """Une offre supprimée ne doit pas revenir par l'import automatique."""
    with db.conn() as c:
        c.execute("INSERT OR IGNORE INTO dismissed (url, at) VALUES ('http://job/3', '2026-01-01')")
    oid, created = db.upsert_offer({"url": "http://job/3", "title": "Offre supprimée"})
    check(oid is None and not created, "import auto : URL supprimée ignorée")
    oid2, created2 = db.upsert_offer({"url": "http://job/3", "title": "Offre rétablie à la main"},
                                     respect_dismissed=False)
    check(oid2 is not None and created2, "ajout manuel : la pierre tombale est levée")
    with db.conn() as c:
        left = c.execute("SELECT COUNT(*) FROM dismissed WHERE url='http://job/3'").fetchone()[0]
    check(left == 0, "pierre tombale supprimée après ajout manuel")


def test_delete_offer():
    """Supprimer une offre pose une pierre tombale : elle ne revient pas."""
    oid, created = db.upsert_offer({"url": "http://job/supprimee", "title": "À supprimer"})
    assert oid is not None and created
    check(db.delete_offer(oid) is True, "suppression : URL retenue (tombstone)")
    with db.conn() as c:
        gone = c.execute("SELECT COUNT(*) FROM offers WHERE id=?", (oid,)).fetchone()[0]
        tomb = c.execute("SELECT COUNT(*) FROM dismissed WHERE url='http://job/supprimee'").fetchone()[0]
    check(gone == 0, "offre absente de la base")
    check(tomb == 1, "URL dans dismissed")
    oid2, created = db.upsert_offer({"url": "http://job/supprimee", "title": "Réimport"})
    check(oid2 is None and not created, "import auto : offre supprimée non récréée")
    try:
        db.delete_offer(999999)
        check(False, "suppression d'une offre inconnue doit lever KeyError")
    except KeyError:
        check(True, "offre inconnue → KeyError")


def test_file_guard():
    """Le service de fichiers ne doit jamais sortir de cv-tailor/output."""
    root = config.CV_OUTPUT_DIR
    for probe in ("../data/hub.db", "../../job-hub/data/hub.db", "/etc/passwd"):
        target = (root / probe).resolve()
        check(not target.is_relative_to(root), f"chemin bloqué: {probe}")


def test_pwa_icons():
    """L'icône du raccourci iPhone existe et est un PNG 180x180 opaque."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    check('rel="apple-touch-icon"' in html, "index.html déclare apple-touch-icon")
    href = html.split('rel="apple-touch-icon"')[1].split('href="')[1].split('"')[0]
    icon = ROOT / href.lstrip("/")
    check(icon.is_file(), f"icône présente sur le disque ({href})")
    data = icon.read_bytes()
    check(data[:8] == b"\x89PNG\r\n\x1a\n", "icône au format PNG")
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    check((width, height) == (180, 180), f"icône en 180x180 (={width}x{height})")
    check(data[25] in (0, 2), "PNG sans canal alpha (iOS rend la transparence en noir)")
    manifest = json.loads((ROOT / "static" / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["icons"]:
        path = ROOT / entry["src"].lstrip("/")
        check(path.is_file(), f"manifeste : {entry['src']} présent")


def test_branding():
    """Nom de l'app et logo fourni : en-tête, favicon et manifeste."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
    manifest = json.loads((ROOT / "static" / "manifest.json").read_text(encoding="utf-8"))
    check("<title>jobhunter</title>" in html, "titre de l'onglet = jobhunter")
    check(manifest["name"] == "jobhunter" and manifest["short_name"] == "jobhunter",
          "manifeste nommé jobhunter")
    check('apple-mobile-web-app-title" content="jobhunter"' in html,
          "titre du raccourci iOS = jobhunter")
    check("<h1>jobhunter</h1>" in html, "marque de l'en-tête = jobhunter")
    check("Candidatures — Paul" not in html, "l'ancien nom a disparu du HTML")
    check("data:image/svg+xml" not in html, "plus de favicon SVG en data-URI")

    # le logo fourni remplace la pastille dégradée
    check(".brand::before" not in css, "la pastille dégradée a disparu du CSS")
    check('class="brand-mark"' in html, "l'en-tête porte le logo en image")
    src = html.split('class="brand-mark"')[1].split('src="')[1].split('"')[0]
    check((ROOT / src.lstrip("/")).is_file(), f"logo de l'en-tête présent ({src})")

    # chaque icône d'onglet existe sur le disque
    icons = [chunk.split('href="')[1].split('"')[0]
             for chunk in html.split('rel="icon"')[1:]]
    check(icons, "index.html déclare au moins une icône")
    for href in icons:
        path = ROOT / href.lstrip("/")
        check(path.is_file() and path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n",
              f"icône PNG présente ({href})")


def _rule(css: str, selector: str) -> str:
    """Corps de la première règle dont le sélecteur exact commence ainsi."""
    idx = css.find(selector)
    if idx < 0:
        return ""
    return css[idx:css.find("}", idx)]


def test_theme_assets():
    """Charte « papier » sobre : une seule police, contours nets, pas de crayonné."""
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    for face in ("inter-latin.woff2", "inter-latin-ext.woff2"):
        check(face in css, f"@font-face déclare {face}")
        check((ROOT / "static" / "fonts" / face).is_file(), f"police présente : {face}")
    check("kalam" not in css.lower(), "l'ancienne police manuscrite a disparu du CSS")
    check("kalam" not in html.lower(), "l'ancienne police manuscrite a disparu du HTML")
    check('id="pencil"' not in html, "le filtre crayon n'est plus défini")
    check("url(#pencil)" not in css, "aucun contour filtré « crayon » restant")
    check("--font-hand" not in css, "plus de famille manuscrite dans les tokens")

    # la typographie unique s'applique à tous les champs textuels
    check("--font-ui" in css, "token --font-ui défini")
    check("var(--font-ui)" in _rule(css, "input, select, textarea, button"),
          "champs de formulaire et boutons : var(--font-ui)")
    fields = _rule(css, "select, textarea, input[type=text]")
    check("font-family: var(--font-ui)" in fields, "select/textarea/input : var(--font-ui)")
    check("var(--font-ui)" in _rule(css, ".search input"), "champ de recherche : var(--font-ui)")
    for selector in (".brand h1", ".toolbar-title h2", ".col-head h2", ".card h3",
                     ".drawer-head h2", ".modal h2", ".detail-title h1", ".md h2"):
        body = _rule(css, selector)
        check(body and "font-family" not in body, f"{selector} hérite de la famille unique")


def test_detail_view_assets():
    """La fiche d'une offre est une vraie vue, bâtie sur la charte existante."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

    check('id="viewOffer"' in html, "index.html porte la vue fiche")
    check('id="tabbar"' in html, "index.html porte la barre d'onglets internes")
    check('id="dExpand"' in html, "le tiroir a un bouton « ouvrir en grand »")
    expand = html.split('id="dExpand"')[1].split(">")[0]
    check("target=" not in expand,
          "« ouvrir en grand » n'ouvre plus de fenêtre du navigateur")
    for needle in ("localStorage", "TABS_KEY", "function renderTabs", "function closeTab"):
        check(needle in js, f"onglets internes : {needle}")
    check("ensureTab(state.offerId)" in js, "la route #/offre/<id> crée son onglet")
    check("'#/offre/' + o.id" in js, "le lien du tiroir pointe sur la fiche")
    check("/^offre\\/(\\d+)/" in js, "le routeur reconnaît #/offre/<id>")
    check('id="oStatus"' in js and 'id="oNotes"' in js,
          "statut et notes modifiables depuis la fiche")
    check("research.markdown" in js and "o.documents" in js,
          "la fiche affiche la recherche entreprise et les documents")

    body = _rule(css, ".detail-body")
    check("grid-template-columns" in body, "fiche en deux colonnes")
    check("var(--paper-card)" in _rule(css, ".panel"), "cartes de la fiche sur --paper-card")
    check("var(--line)" in _rule(css, ".panel"), "filet 1 px existant, pas de nouvelle ombre dure")
    for token in ("--good", "--warn", "--bad"):
        check(token in css, f"jeton d'état {token} défini")


def test_doc_helpers():
    """Nommage des fichiers et garde-fous de /api/offers/<id>/doc/<kind>."""
    import files as docfiles

    check(docfiles.doc_filename("cv_pdf", "Groupe VYV", "2026-10-30")
          == "CV_Groupe-VYV_2026-10-30.pdf", "nom de CV lisible et sans accent")
    check(docfiles.doc_filename("lm_docx", "Brief IA", "2026-10-30")
          == "Lettre_Brief-IA_2026-10-30.docx", "nom de lettre lisible")
    try:
        docfiles.doc_filename("autre", "X", "2026-01-01")
        check(False, "type de document inconnu doit lever")
    except ValueError:
        check(True, "type de document inconnu refusé")

    root = Path(tmp) / "output"
    out = root / "2026-10-30_acme_ds"
    out.mkdir(parents=True, exist_ok=True)
    (out / "cv_fr.pdf").write_bytes(b"%PDF-1.4")
    files_map = {"cv_pdf": "cv_fr.pdf", "lm_pdf": "absent.pdf"}
    check(docfiles.resolve_doc(out, files_map, "cv_pdf", root) == (out / "cv_fr.pdf").resolve(),
          "document existant résolu")
    check(docfiles.resolve_doc(out, files_map, "lm_pdf", root) is None,
          "fichier annoncé mais absent → None")
    check(docfiles.resolve_doc(out, {"cv_pdf": "../../data/hub.db"}, "cv_pdf", root) is None,
          "traversée de chemin refusée")
    docs = docfiles.documents(out, files_map, "Acme", "2026-10-30", root)
    check(len(docs) == 1 and docs[0]["filename"] == "CV_Acme_2026-10-30.pdf",
          f"un seul document servi : {docs}")


def test_offer_payload():
    """GET /api/offers/<id> joint documents nommés + recherche entreprise."""
    import app as app_module

    oid, _ = db.upsert_offer({"url": "http://job/detail", "title": "Data Scientist",
                              "company": "Acme", "score": 80})
    assert oid is not None
    root = Path(tmp) / "payload"
    out = root / "2026-10-30_acme_ds"
    out.mkdir(parents=True, exist_ok=True)
    (out / "cv_fr.pdf").write_bytes(b"%PDF-1.4")
    (out / "cv_fr.docx").write_bytes(b"PK")
    (out / "company_research.md").write_text("# Acme\n\nFondée en 1999.", encoding="utf-8")
    manifest = {"status": "ok", "company_summary": "Acme vend des logiciels.",
                "company_research": "company_research.md"}
    with db.conn() as c:
        c.execute(
            "INSERT INTO runs (offer_id, state, output_dir, files, manifest, created_at)"
            " VALUES (?, 'done', ?, ?, ?, ?)",
            (oid, str(out), json.dumps({"cv_pdf": "cv_fr.pdf", "cv_docx": "cv_fr.docx"}),
             json.dumps(manifest), db.now()),
        )
    old = app_module.CV_OUTPUT
    app_module.CV_OUTPUT = root
    try:
        payload = app_module.get_offer(oid)
        kinds = [d["kind"] for d in payload["documents"]]
        check(kinds == ["cv_pdf", "cv_docx"], f"documents présents seulement : {kinds}")
        check(payload["documents"][0]["filename"].startswith("CV_Acme_"),
              "nom de fichier téléchargé parlant")
        check(payload["research"]["kind"] == "file"
              and "Fondée en 1999" in payload["research"]["markdown"],
              "recherche entreprise lue depuis le dossier de candidature")

        # Sans fichier de recherche : repli sur le résumé du manifest, annoncé.
        (out / "company_research.md").unlink()
        payload = app_module.get_offer(oid)
        check(payload["research"]["kind"] == "summary"
              and payload["research"]["markdown"] == "Acme vend des logiciels.",
              "repli sur company_summary, signalé comme résumé")
        check(payload["documents"], "les documents restent servis")
    finally:
        app_module.CV_OUTPUT = old


def test_apply_schema_and_enqueue():
    """Migration additive + file d'attente du lien de candidature."""
    with db.conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(offers)")}
    check({"apply_url", "apply_state", "apply_at", "apply_alts"} <= cols,
          "colonnes de candidature présentes après init_db")

    import linkhunt

    oid, _ = db.upsert_offer({"url": "http://job/lien", "title": "Data Scientist",
                              "company": "Acme"})
    assert oid is not None
    check(linkhunt.enqueue(oid) == "queued", "enqueue passe l'offre en file")
    check(linkhunt.enqueue(oid) == "queued", "pas de doublon quand la recherche est en file")
    with db.conn() as c:
        check(db.apply_state(c, oid) == "queued", "état persisté en base")
        db.set_apply(c, oid, "found", url="https://acme.example/jobs/1", kind="ats",
                     confidence="high", note="page ATS de l'entreprise")
        check(db.apply_state(c, oid) == "found", "résultat enregistré")
        # un état transitoire ne doit pas effacer le lien déjà trouvé
        db.set_apply(c, oid, "running")
        row = c.execute("SELECT apply_url FROM offers WHERE id=?", (oid,)).fetchone()
        check(row["apply_url"] == "https://acme.example/jobs/1",
              "un run qui démarre ne perd pas le lien existant")
        db.set_apply(c, oid, "found", url="https://acme.example/jobs/1", kind="ats",
                     confidence="high", note="page ATS de l'entreprise")
    check(linkhunt.enqueue(oid) == "found", "un lien trouvé n'est pas recherché à nouveau")
    check(linkhunt.enqueue(oid, force=True) == "queued", "relance possible avec force")
    with db.conn() as c:
        db.set_apply(c, oid, "manual", url="https://acme.example/postuler", kind="manual",
                     confidence="high")
        check(db.apply_state(c, oid) == "manual", "saisie manuelle tracée")
        r = db.row_to_offer(c.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone())
    check(r["apply"]["url"] == "https://acme.example/postuler"
          and r["apply"]["kind"] == "manual" and "apply_url" not in r,
          "row_to_offer expose un objet apply et masque les colonnes brutes")


def test_linkhunt_result():
    """Le résultat de l'agent est normalisé ; aucune URL non http n'est retenue."""
    import linkhunt

    ok = linkhunt.normalise({"status": "ok", "apply_url": " https://x.example/j/1 ",
                             "kind": "site", "confidence": "high", "reason": "page carrière",
                             "alternatives": [{"url": "https://x.example/j/1", "kind": "board"},
                                              {"url": "javascript:alert(1)"},
                                              {"url": "https://board.example/x", "kind": "board",
                                               "note": "même annonce"}]})
    check(ok["url"] == "https://x.example/j/1" and ok["kind"] == "site", "URL nettoyée")
    check(len(ok["alternatives"]) == 1 and ok["alternatives"][0]["url"] == "https://board.example/x",
          "alternatives filtrées (doublon et javascript: écartés)")

    bad = linkhunt.normalise({"status": "ok", "apply_url": "pas une url"})
    check(bad["status"] == "failed" and bad["url"] is None,
          "status ok sans URL valide → échec explicite")

    nf = linkhunt.normalise({"status": "not_found", "reason": "offre retirée"})
    check(nf["status"] == "not_found" and nf["reason"] == "offre retirée", "not_found conservé")

    tmp_json = Path(tmp) / "link.json"
    tmp_json.write_text(json.dumps({"status": "ok", "apply_url": "https://acme.example/a",
                                    "kind": "ats", "confidence": "medium", "reason": "ATS"}),
                        encoding="utf-8")
    parsed = linkhunt.parse_result(tmp_json, "")
    check(parsed["status"] == "ok" and parsed["confidence"] == "medium", "résultat lu depuis le fichier")
    tmp_json.unlink()
    log = 'bavardage\n```json\n{"status": "ok", "apply_url": "https://acme.example/b", "kind": "site"}\n```\nLINKFILE /x'
    parsed = linkhunt.parse_result(tmp_json, log)
    check(parsed["url"] == "https://acme.example/b", "repli : JSON lu dans le log si le fichier manque")
    parsed = linkhunt.parse_result(tmp_json, "rien du tout")
    check(parsed["status"] == "failed", "aucun JSON → échec, pas d'invention")


def test_linkhunt_prompt_and_command():
    import linkhunt

    prompt = linkhunt.build_prompt(
        {"title": "Data Scientist", "company": "Acme", "url": "https://board.example/1",
         "location": "Paris", "contract": "CDI", "source": "adzuna"},
        Path(tmp) / "offer_1.json",
    )
    for needle in ("Acme", "Data Scientist", "https://board.example/1", "offer_1.json",
                   "LINKFILE"):
        check(needle in prompt, f"prompt contient {needle}")
    cmd = linkhunt.build_command(Path("/tmp/p.txt"))
    check("--source" not in cmd, "aucun --source dans la commande de recherche")
    check(cmd[cmd.index("-s") + 1] == "application-link-hunt", "skill de recherche chargé")
    check(cmd[cmd.index("-t") + 1] == "web,file", "toolsets web+file seulement")
    check(str(config.BASE_DIR) in cmd, "--in pointe sur le dépôt du hub")


def test_apply_trigger_and_manual_override():
    """Passer en À postuler lance la recherche ; l'URL manuelle gagne."""
    import app as app_module

    oid, _ = db.upsert_offer({"url": "http://job/trigger", "title": "ML Engineer",
                              "company": "Beta"})
    assert oid is not None
    app_module.patch_offer(oid, app_module.OfferPatch(status="shortlist"))
    with db.conn() as c:
        check(db.apply_state(c, oid) == "queued", "passage en À postuler → recherche en file")

    app_module.patch_offer(oid, app_module.OfferPatch(apply_url="https://beta.example/postuler"))
    with db.conn() as c:
        row = c.execute("SELECT apply_url, apply_state FROM offers WHERE id=?", (oid,)).fetchone()
    check(row["apply_url"] == "https://beta.example/postuler" and row["apply_state"] == "manual",
          "URL collée à la main enregistrée")

    app_module.patch_offer(oid, app_module.OfferPatch(apply_url="javascript:alert(1)"))
    with db.conn() as c:
        row = c.execute("SELECT apply_url, apply_state FROM offers WHERE id=?", (oid,)).fetchone()
    check(row["apply_url"] is None and row["apply_state"] == "idle",
          "URL non http refusée et lien effacé")


def test_config_paths():
    """Aucun chemin personnel en dur : tout passe par config.py + l'environnement."""
    sources = ["app.py", "config.py", "db.py", "files.py", "ftdemarches.py",
               "ingest.py", "linkhunt.py", "worker.py",
               "start.sh", "scripts/issue-branch.sh"]
    offenders = []
    for name in sources:
        p = ROOT / name
        if not p.is_file():
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if "/home/" in line or "/Users/" in line:
                offenders.append(f"{name}:{i}")
    check(not offenders, f"aucun chemin absolu de foyer en dur ({', '.join(offenders)})")

    # Les valeurs par défaut sont calculées, jamais écrites : on les lit dans un
    # sous-processus dont l'environnement ne porte aucun HUB_* (le bac à sable du
    # test, lui, force HUB_DB).
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HUB_", "CV_TAILOR", "CV_OUTPUT"))}
    out = subprocess.run(
        [sys.executable, "-c", "import json, config; print(json.dumps({"
         "'db': str(config.DB_PATH), 'cv': str(config.CV_TAILOR_DIR), "
         "'out': str(config.CV_OUTPUT_DIR), 'inbox': str(config.INBOX_PATH), "
         "'sent': str(config.SENT_LOG_PATH)}))"],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
    )
    check(out.returncode == 0, f"config s'importe sans variable d'environnement ({out.stderr[-200:]})")
    defaults = json.loads(out.stdout)
    check(defaults["db"] == str((ROOT / "data" / "hub.db").resolve()), f"DB par défaut : {defaults['db']}")
    check(defaults["cv"] == str((Path.home() / "cv-tailor").resolve()), f"cv-tailor par défaut : {defaults['cv']}")
    check(defaults["out"] == str((Path(defaults["cv"]) / "output")), f"sortie sous cv-tailor : {defaults['out']}")
    check(defaults["inbox"] == str((Path.home() / "job-hunter" / "inbox.jsonl").resolve()),
          f"inbox par défaut : {defaults['inbox']}")
    check(Path(defaults["sent"]).parent == Path(defaults["inbox"]).parent, "sent.jsonl à côté de l'inbox")

    # Une valeur fournie par l'environnement gagne (HUB_DB du bac à sable).
    check(config.DB_PATH == Path(os.environ["HUB_DB"]).resolve(), "HUB_DB surcharge la valeur par défaut")


def test_prompt_paths():
    """Le prompt de l'agent ne contient plus ni chemin figé ni adresse en dur."""
    import worker

    prompt, dirname = worker.build_prompt({
        "title": "Data Scientist", "company": "Acme", "url": "https://example.invalid/1",
        "description": "d" * 300, "matched": ["Python"], "gaps": [],
    })
    check(str(config.CV_OUTPUT_DIR / dirname) in prompt, "dossier de sortie dérivé de la config")
    check(prompt.count(str(config.CV_OUTPUT_DIR)) == 2,
          "prompt : dossier + manifest, tous deux calculés (aucun chemin figé)")
    check(config.OWNER_NAME in prompt, "propriétaire injecté depuis la config")
    # Invariant : plus aucune étape de mail dans le prompt (Paul lit tout dans
    # le hub). Ni adresse, ni demande d'envoi, ni champ email_sent attendu.
    check("@" not in prompt, "aucune adresse de mail dans le prompt")
    check("archive" not in prompt.lower(), "aucune étape d'archive dans le prompt")
    check("email_sent" not in prompt, "le manifeste demandé ne porte plus email_sent")
    check("mail" not in prompt.lower() or "aucun mail" in prompt.lower(),
          "le prompt ne demande pas d'envoi")


def test_health_redaction():
    """/api/health et les erreurs 500 ne doivent pas divulguer de chemin absolu."""
    import app as app_module

    payload = app_module.health()
    check(payload["ok"] is True, "health répond ok")
    check(all("/" not in str(v) for v in payload.values()), f"health sans chemin : {payload}")

    home = str(Path.home())
    check(app_module._redact(f"OSError: {home}/cv-tailor/x").endswith("~/cv-tailor/x"),
          "les chemins du foyer sont expurgés dans les erreurs")
    check(app_module._redact("ValueError: rien à voir") == "ValueError: rien à voir",
          "un message sans chemin reste intact")


def test_worker_command():
    """La commande de l'agent ne doit porter aucun `--source` (Hermes refuse les
    sources inconnues de son gateway et le run échoue au démarrage)."""
    import worker

    cmd = worker.build_command(Path("/tmp/run_1.txt"))
    check("--source" not in cmd, "aucun --source dans la commande de l'agent")
    check(cmd[1:3] == ["chat", "--query-file"], f"commande inattendue : {cmd[:3]}")
    for flag in ("--oneshot", "-s", "-t", "--in", "--run-budget"):
        check(flag in cmd, f"{flag} présent")
    check(cmd[cmd.index("-s") + 1] == "cv-application-tailor", "skill d'adaptation chargé")
    check(cmd[cmd.index("-t") + 1] == "web,file,terminal", "toolsets attendus")
    check(cmd[cmd.index("--in") + 1] == str(config.CV_TAILOR_DIR), "--in pointe sur cv-tailor")
    check(worker.HERMES == config.HERMES_BIN, "binaire hermes issu de la config")


def test_liveness_classify():
    import liveness

    for code in (200, 301):
        check(liveness.classify(code) == "ok", f"{code} → ok")
    for code in (404, 410):
        check(liveness.classify(code) == "gone", f"{code} → gone")
    for code in (403, 429, 503, 999, None):
        check(liveness.classify(code) == "unknown", f"{code} → unknown")
    check(liveness.probe("ftp://example.org/x") == ("unknown", None),
          "schéma non http : non vérifiable, sans réseau")


def test_liveness_closed_page():
    """Un 200 ne suffit pas : page de listing expirée, ou candidatures fermées."""
    import liveness

    LI = "https://fr.linkedin.com/jobs/view/data-scientist-at-x-123"
    LISTING = "https://fr.linkedin.com/jobs/x-emplois?trk=expired_jd_redirect"

    check(not liveness.is_expired_redirect(LI, LI), "toujours la fiche : pas expiré")
    check(liveness.is_expired_redirect(LI, LISTING),
          "redirection trk=expired_jd_redirect → expiré")
    check(liveness.is_expired_redirect(LI, "https://fr.linkedin.com/jobs/x-emplois"),
          "LinkedIn hors /jobs/view/ → expiré")
    check(not liveness.is_expired_redirect("https://www.adzuna.fr/details/1",
                                            "https://www.adzuna.fr/details/2"),
          "hors LinkedIn : la règle ne s'applique pas")

    check(liveness.classify_page(200, LI, LISTING, "") == "gone",
          "200 final sur une page de listing → gone")
    check(liveness.classify_page(200, LI, LI,
                                 '<figure class="closed-job closed-job__flavor">…') == "closed",
          "classe closed-job → candidatures closes")
    check(liveness.classify_page(
        200, LI, LI, "<figcaption>Les candidatures ne sont plus acceptées</figcaption>") == "closed",
          "« Les candidatures ne sont plus acceptées » → closed")
    check(liveness.classify_page(200, LI, LI, "No longer accepting applications") == "closed",
          "« no longer accepting applications » → closed")
    check(liveness.classify_page(200, LI, LI,
                                 "<div>Offres similaires : Data Analyst</div>") == "ok",
          "page vivante sans marqueur → ok")
    check(liveness.classify_page(429, LI, LI, "") == "unknown",
          "429 (LinkedIn limite) → non vérifiable, jamais gone")
    check(liveness.classify_page(410, LI, LI, "") == "gone", "410 → gone")


def test_url_state_migration():
    db.init_db()
    with db.conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(offers)")}
    check({"url_state", "url_checked_at"} <= cols, "colonnes url_state / url_checked_at créées")
    oid, _ = db.upsert_offer({"url": "https://job/alive-mig", "title": "ML Engineer"})
    with db.conn() as c:
        before = db.row_to_offer(c.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone())
    check("url_state" in before and before["url_state"] is None
          and before["url_checked_at"] is None, "offre jamais vérifiée : états à None")
    db.set_url_state(oid, "gone")
    with db.conn() as c:
        after = db.row_to_offer(c.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone())
    check(after["url_state"] == "gone" and after["url_checked_at"],
          "set_url_state écrit l'état et la date")
    try:
        db.set_url_state(oid, "peut-être")
        raise AssertionError("état d'URL inconnu accepté")
    except ValueError:
        check(True, "état d'URL inconnu refusé")


def test_check_alive_endpoint_offline():
    """Le bouton « Rafraîchir + vérifier », sans réseau : probe et ingest simulés."""
    import app as app_module
    import liveness

    dead, _ = db.upsert_offer({"url": "https://job/alive-dead", "title": "Data Analyst"})
    live, _ = db.upsert_offer({"url": "https://job/alive-live", "title": "Data Engineer"})
    kept, _ = db.upsert_offer({"url": "https://job/alive-kept", "title": "MLOps"})
    with db.conn() as c:
        db.set_status(c, kept, "shortlist")
    ids = [oid for oid, _ in db.offers_to_check()]
    check(dead in ids and live in ids and kept not in ids,
          "seules les offres nouvelles sont à vérifier")

    import threading

    seen = []
    gate = threading.Event()   # retient le lot tant que le second clic n'a pas eu lieu

    def fake_probe(url, timeout=8.0):
        gate.wait(5)
        seen.append(url)
        if url.endswith("alive-dead"):
            return "gone", 404
        if url.endswith("alive-live"):
            return "ok", 200
        raise RuntimeError("hôte injoignable")   # doit être avalé, pas arrêter le lot

    old_probe, old_ingest = liveness.probe, ingest.ingest_inbox
    liveness.probe = fake_probe
    ingest.ingest_inbox = lambda verbose=False: {"read": 2, "created": 2, "updated": 0,
                                                 "skipped": 0, "errors": 0}
    try:
        out = app_module.check_alive()
        check(out["ingested"] == 2 and out["running"] is True and out["queued"] >= 2,
              f"réponse de l'endpoint : {out}")
        first = liveness._thread
        again = liveness.enqueue_check()
        check(again["running"] is True and again["started_at"] == out["started_at"]
              and liveness._thread is first, "un second clic ne lance pas un second lot")
        gate.set()
        liveness._thread.join(timeout=10)
        check(not liveness._thread.is_alive(), "le lot se termine")
    finally:
        liveness.probe, ingest.ingest_inbox = old_probe, old_ingest

    with db.conn() as c:
        st = {r["id"]: r["url_state"] for r in c.execute(
            "SELECT id, url_state FROM offers WHERE id IN (?,?,?)", (dead, live, kept))}
    check(st[dead] == "gone", "404 → disparue")
    check(st[live] == "ok", "200 → répond")
    check(st[kept] is None, "offre non nouvelle : jamais vérifiée")
    check(all("alive-kept" not in u for u in seen), "aucune sonde sur une offre suivie")


def test_shortlist_check_column():
    """La colonne « À postuler » se vérifie aussi, sans relire l'inbox."""
    import app as app_module
    import liveness
    from fastapi import HTTPException

    live, _ = db.upsert_offer({"url": "https://job/shortlist-live", "title": "Data Scientist"})
    dead, _ = db.upsert_offer({"url": "https://job/shortlist-dead", "title": "Data Analyst"})
    blank, _ = db.upsert_offer({"url": "  ", "title": "Sans URL"})
    sent, _ = db.upsert_offer({"url": "https://job/already-sent", "title": "Déjà postulé"})
    with db.conn() as c:
        for oid in (live, dead, blank):
            db.set_status(c, oid, "shortlist")
        db.set_status(c, sent, "applied")

    ids = [oid for oid, _ in db.offers_to_check("shortlist")]
    check(live in ids and dead in ids, "les offres « À postuler » sont à vérifier")
    check(sent not in ids, "une candidature déjà envoyée n'est pas sondée")
    check(blank not in ids, "sans URL http(s) : rien à sonder")
    both = [oid for oid, _ in db.offers_to_check(("shortlist", "applied"))]
    check(sent in both and live in both, "offers_to_check accepte plusieurs statuts")

    calls = []

    def fake_probe(url, timeout=8.0):
        calls.append(url)
        return ("gone", 404) if url.endswith("dead") else ("ok", 200)

    def no_ingest(verbose=False):
        raise AssertionError("l'inbox ne doit pas être relue pour une colonne du suivi")

    old_probe, old_ingest = liveness.probe, ingest.ingest_inbox
    liveness.probe, ingest.ingest_inbox = fake_probe, no_ingest
    try:
        try:
            app_module.check_alive("applied")
            raise AssertionError("colonne non vérifiable acceptée")
        except HTTPException as e:
            check(e.status_code == 400, "colonne suivie : vérification refusée")

        out = app_module.check_alive("shortlist")
        check(out["status"] == "shortlist" and out["ingested"] == 0,
              f"réponse de l'endpoint colonne : {out}")
        check(out["running"] is True and out["queued"] >= 2,
              "le lot porte sur les annonces À postuler")
        liveness._thread.join(timeout=10)
        check(not liveness._thread.is_alive(), "le lot de la colonne se termine")
    finally:
        liveness.probe, ingest.ingest_inbox = old_probe, old_ingest

    with db.conn() as c:
        st = {r["id"]: r["url_state"] for r in c.execute(
            "SELECT id, url_state FROM offers WHERE id IN (?,?,?,?)", (live, dead, blank, sent))}
    check(st[dead] == "gone" and st[live] == "ok", "404 → disparue, 200 → répond (colonne)")
    check(st[sent] is None, "l'offre déjà postulée reste non vérifiée")
    check(all("already-sent" not in u for u in calls), "aucune sonde sur une candidature envoyée")


def test_shortlist_check_assets():
    """Le bouton « vérifier » de la colonne À postuler est câblé — et lui seul."""
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    pipe = js.split("function renderPipeline")[1].split("async function move")[0]
    card = js.split("function cardPipe")[1].split("function renderNew")[0]
    alive = js.split("const ALIVE_LABEL")[1].split("state.tabs = loadTabs()")[0]

    check("const LIVENESS_COLS = ['shortlist'];" in js,
          "seule la colonne À postuler est vérifiable")
    check("LIVENESS_COLS.includes(st)" in js,
          "le bouton est conditionné à LIVENESS_COLS")
    check('data-check="${st}"' in js and "colCheckBtn(st)" in pipe,
          "l'entête de la colonne porte le bouton")
    check("runAliveCheck(b.dataset.check, b)" in pipe, "bouton de colonne câblé")
    check("o.status === 'shortlist' ? aliveChip(o) : ''" in card,
          "la puce de résultat apparaît sur les cartes À postuler")
    check("function aliveBatch(status)" in alive and "o.status === status" in alive,
          "le lot porte sur le statut demandé")
    check("'/api/offers/check-alive?status=' + encodeURIComponent(status)" in alive,
          "l'endpoint reçoit le statut")
    check("runAliveCheck('new', $('#checkAlive'))" in js,
          "la vue Nouvelles garde son bouton")
    check("run.status === 'new' ? 'new' : 'pipeline'" in alive,
          "quitter la vue concernée arrête le suivi")
    check("aliveRun" not in js, "l'ancien état global unique a disparu")


def test_gone_offers_hidden():
    """Les annonces disparues ou closes sont masquées par défaut, jamais supprimées."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    new_view = js.split("function renderNew")[1].split("function renderPipeline")[0]

    check('id="toggleGone"' in html, "index.html porte le basculement « expirées »")
    check("hidden" in html.split('id="toggleGone"')[1].split(">")[0],
          "le basculement est masqué tant qu'il n'y a rien à révéler")
    check("showGone: false" in js, "état initial : les expirées sont masquées")
    check("function isExpired" in js and "o.url_state === 'gone'" in js
          and "o.url_state === 'closed'" in js,
          "isExpired couvre disparue ET candidatures closes")
    check("all.filter((o) => !isExpired(o))" in new_view,
          "la grille n'affiche pas les expirées par défaut")
    check("$('#toggleGone').onclick" in js, "le basculement est câblé")
    check("masquer les expirées" in new_view and "afficher les expirées (" in new_view,
          "libellés du basculement")
    check("expirée${plural(hidden)} masquée" in new_view,
          "le compteur annonce le nombre de masquées")
    check("Plus aucune annonce en ligne." in new_view,
          "tout expiré : la vue le dit au lieu de « rien de neuf »")
    check("DELETE" not in new_view and "/api/offers/" not in new_view,
          "masquer est un filtre d'affichage : aucun appel d'écriture")
    check("candidatures closes" in js and "non vérifiable" in js,
          "les puces distinguent disparue, close et non vérifiable")


def test_stale_offers_hidden():
    """Une « nouvelle » offre trop vieille est masquée comme une morte : la vue
    est une file d'actualité, pas un stock. Filtre d'affichage, zéro écriture."""
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    new_view = js.split("function renderNew")[1].split("function renderPipeline")[0]
    stats = js.split("function renderStats")[1].split("function ")[0]

    check("const EXPIRY_DAYS = 30" in js, "le seuil d'ancienneté est nommé (30 jours)")
    check("function ageDays" in js, "l'âge d'une offre est calculé depuis found_at")
    check("ageDays(o) > EXPIRY_DAYS" in js,
          "isExpired couvre aussi l'ancienneté, pas seulement le lien mort")
    check("Number.isFinite(t)" in js or "isFinite" in js,
          "une date absente ou invalide ne périme pas l'offre")
    check("all.filter((o) => !isExpired(o))" in new_view,
          "la grille applique le seuil")
    check("!isExpired(o)).length" in stats and "s.by_status.new" in stats,
          "le badge compte les offres affichables, avec repli sur les stats serveur")
    check("DELETE" not in new_view and "/api/offers/" not in new_view,
          "masquer reste un filtre d'affichage : aucun appel d'écriture")


def test_ft_payload_and_message():
    """Les trois démarches se déduisent de l'offre, rien n'est inventé."""
    import ftdemarches as ft

    p = ft.payload({"company": "Giotto.ai", "title": "Junior ML Engineer",
                    "applied_at": "2026-11-12T17:00:21+01:00"})
    check(p["date"] == "12/11/2026", "date convertie au format JJ/MM/AAAA")
    check(p["site_recherche"] == "job-hunter (mon site)", "site de recherche figé")
    check(p["site_cv"] == "cv-tailor (mon site)", "site du CV figé")
    msg = ft.message(p)
    check("Giotto.ai" in msg and "Junior ML Engineer" in msg,
          "la question Telegram porte les champs exacts")
    check("Commentaire : vide" in msg, "le commentaire vide est annoncé")
    check("« go »" in msg, "la question demande go / pas go")
    for bad in ({"title": "", "company": "X", "applied_at": "2026-11-12"},
                {"title": "T", "company": "", "applied_at": "2026-11-12"},
                {"title": "T", "company": "X", "applied_at": ""}):
        try:
            ft.payload(bad)
            raise AssertionError("offre incomplète acceptée")
        except ft.MissingData:
            check(True, "offre sans entreprise, métier ou date refusée")



def test_ft_reply_and_fail_closed():
    """Un go explicite ; sans bot configuré, aucune saisie (échec fermé)."""
    import ftdemarches as ft

    check(ft.parse_reply("go") == "go", "« go » reconnu")
    check(ft.parse_reply("  GO !  ".replace("!", "")) == "go", "casse et espaces ignorés")
    check(ft.parse_reply("Oui") == "go", "« oui » vaut go")
    check(ft.parse_reply("non") == "no", "« non » reconnu")
    check(ft.parse_reply("peut-être") is None, "réponse ambiguë ignorée")
    check(ft.parse_reply(None) is None, "message vide ignoré")

    oid, _ = db.upsert_offer({"url": "http://job/ft-offline", "title": "Data Scientist",
                              "company": "Gamma"})
    check(oid is not None, "offre de test créée")
    # Le test est hermétique : un `.env` exporté dans le shell ne doit pas le
    # faire passer pour configuré.
    saved = (ft.TG_TOKEN, ft.TG_CHAT_ID)
    ft.TG_TOKEN = ft.TG_CHAT_ID = ""
    try:
        check(not ft.configured(), "sans identifiants, le bot n'est pas configuré")
        check(ft.enqueue(oid) == "blocked", "sans Telegram : bloqué, rien n'est écrit")
        with db.conn() as c:
            row = c.execute("SELECT ft_state, ft_note FROM offers WHERE id=?",
                            (oid,)).fetchone()
        check(row["ft_state"] == "blocked" and "Telegram" in (row["ft_note"] or ""),
              "le blocage est tracé sur l'offre avec sa raison")
    finally:
        ft.TG_TOKEN, ft.TG_CHAT_ID = saved


def test_ft_prompt_and_command():
    """Le prompt interdit de cocher Oui/Non ; la commande n'a aucun --source."""
    import ftdemarches as ft

    p = ft.payload({"company": "Giotto.ai", "title": "Junior ML Engineer",
                    "applied_at": "2026-11-12T17:00:21+01:00"})
    prompt = ft.build_prompt(p, Path("/tmp/ft_out.json"))
    check("france-travail-admin" in prompt, "le prompt nomme le skill")
    check("L'avez-vous fait" in prompt and "JAMAIS" in prompt,
          "le prompt interdit de répondre à « L'avez-vous fait ? »")
    check("Commentaire" in prompt and "vide" in prompt,
          "le prompt impose un commentaire vide")
    check(ft.SITE_RECHERCHE in prompt and ft.SITE_CV in prompt,
          "les deux valeurs de site sont dans le prompt")

    cmd = ft.build_command(Path("/tmp/ft_prompt.txt"))
    check("--source" not in cmd, "aucun --source dans la commande d'agent")
    check(cmd[1:3] == ["chat", "--query-file"], f"commande inattendue : {cmd[:3]}")
    check(cmd[cmd.index("--query-file") + 1].endswith("ft_prompt.txt"),
          "--query-file porte le prompt")
    check("--oneshot" in cmd, "--oneshot présent")
    check(cmd[cmd.index("-s") + 1] == "france-travail-admin", "skill France Travail chargé")
    # `--in` attend un répertoire : le passer sur un fichier de prompt tue le run
    # avant le premier appel modèle (incident #62). Tout `--in` doit en être un.
    if "--in" in cmd:
        check(Path(cmd[cmd.index("--in") + 1]).is_dir(),
              "--in ne pointe que sur un répertoire existant")

    # Un run mort sans JSON doit dire pourquoi : la dernière ligne du CLI.
    log = ("$ hermes chat --oneshot -s france-travail-admin --in /x/prompt.txt\n\n"
           "Error: --in directory not found: /x/prompt.txt\n")
    note = ft.launch_failure(1, log)
    check("code 1" in note and "--in directory not found" in note,
          f"l'échec de lancement cite la cause du CLI : {note}")
    check(ft.launch_failure(1, "").endswith("aucune sortie"),
          "log vide : pas de trace vide dans la note")


def test_ft_trigger_on_applied():
    """Passer en « postulé » déclenche la demande ; une deuxième fois non."""
    import app as app_module
    import ftdemarches as ft

    oid, _ = db.upsert_offer({"url": "http://job/ft-applied", "title": "IA Engineer",
                              "company": "Delta"})
    with db.conn() as c:
        check(db.ft_state(c, oid) == "idle", "une nouvelle offre ne demande rien")
    saved = (ft.TG_TOKEN, ft.TG_CHAT_ID)
    ft.TG_TOKEN = ft.TG_CHAT_ID = ""
    try:
        app_module.patch_offer(oid, app_module.OfferPatch(status="applied"))
        with db.conn() as c:
            check(db.ft_state(c, oid) == "blocked",
                  "passage en postulé déclenche (bloqué ici faute de bot)")

        # Une offre déjà traitée ne repart pas toute seule : pas de doublon.
        with db.conn() as c:
            db.set_ft(c, oid, "done", note="trois démarches créées")
        check(ft.enqueue(oid) == "done", "une offre déjà traitée n'est pas relancée")
        check(ft.enqueue(oid, force=True) == "blocked",
              "relance explicite possible (bouton), toujours soumise au go")
    finally:
        ft.TG_TOKEN, ft.TG_CHAT_ID = saved


def test_ft_detail_panel_assets():
    """La fiche d'offre expose l'état des démarches et un bouton de relance."""
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    panel = js.split("function ftPanel")[1].split("function applyPanel")[0]
    check("FT_LABELS" in js and "expiré — pas de réponse dans les 30 minutes" in js,
          "les états des démarches sont traduits en clair")
    check("id=\"oFt\"" in panel, "la fiche a un bouton dédié")
    check("disabled" in panel, "le bouton est inactif pendant un traitement")
    check("'créer les démarches'" in panel and "'refaire les démarches'" in panel,
          "le libellé change une fois les démarches créées")
    check("['declined', 'expired', 'failed', 'partial', 'blocked']" in panel,
          "les états d'échec affichent leur raison")

    wiring = js.split("$('#oFt').onclick")[1].split("$('#oDelete').onclick")[0]
    check("/ft-demarches" in wiring and "method: 'POST'" in wiring,
          "le bouton appelle la route de relance")
    check("confirm(" in wiring, "la relance demande confirmation avant d'envoyer")
    check("api/offers/" in wiring and "PATCH" not in wiring and "DELETE" not in wiring,
          "le bouton ne modifie ni l'offre ni son statut")

    check('<p class="sect-title">France Travail</p>' in js
          and "${ftPanel(o)}" in js, "un panneau France Travail est rendu dans le rail")
    check(js.count("${ftPanel(o)}") == 1,
          "le panneau est rendu une seule fois (l'autre occurrence est sa définition)")


def test_ft_payload_exposed():
    """GET /api/offers/<id> expose l'état des démarches en objet `ft`."""
    import app as app_module

    oid, _ = db.upsert_offer({"url": "http://job/ft-payload", "title": "ML Ops",
                              "company": "Epsilon"})
    with db.conn() as c:
        db.set_ft(c, oid, "declined", note="refusé sur Telegram")
    payload = app_module.get_offer(oid)
    check(payload["ft"]["state"] == "declined", "l'état est servi dans `ft.state`")
    check(payload["ft"]["note"] == "refusé sur Telegram", "la raison accompagne l'état")
    check("ft_state" not in payload, "les colonnes brutes ne fuient pas dans la réponse")


def test_run_pid_column():
    """Le pid de l'agent est tracé : c'est ce qui permet de l'adopter après un restart."""
    db.init_db()
    with db.conn() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(runs)")}
    check("pid" in cols, "colonne runs.pid migrée")
    check("interrupted" in db.RUN_STATES, "statut interrupted déclaré")
    with db.conn() as c:
        oid, _ = db.upsert_offer({"url": "http://job/pid", "title": "Pid"})
        rid = c.execute("INSERT INTO runs (offer_id, state, pid, created_at) VALUES (?,?,?,?)",
                        (oid, "done", 4242, db.now())).lastrowid
        rows = [db.row_to_run(r) for r in c.execute("SELECT * FROM runs WHERE id=?", (rid,))]
    check("pid" not in rows[0], "le pid ne sort pas dans la charge API")


def test_next_queued_run_serialised():
    """Rien ne part tant qu'un run tourne (build/ de cv-tailor est partagé)."""
    oid, _ = db.upsert_offer({"url": "http://job/serial", "title": "Serial"})
    with db.conn() as c:
        first = c.execute("INSERT INTO runs (offer_id, state, created_at) VALUES (?,?,?)",
                          (oid, "queued", db.now())).lastrowid
        second = c.execute("INSERT INTO runs (offer_id, state, created_at) VALUES (?,?,?)",
                           (oid, "queued", db.now())).lastrowid
        row = db.next_queued_run(c)
        check(row is not None and row["id"] == first, "le premier run en file part")
        c.execute("UPDATE runs SET state='running' WHERE id=?", (first,))
        check(db.next_queued_run(c) is None, "file bloquée par le run en cours")
        c.execute("UPDATE runs SET state='done' WHERE id=?", (first,))
        row = db.next_queued_run(c)
        check(row is not None and row["id"] == second, "la file reprend après la fin du run")


def test_worker_pid_helpers():
    import worker

    check(worker._pid_alive(os.getpid()), "pid vivant reconnu")
    check(not worker._pid_alive(None), "sans pid, personne n'est vivant")
    check(not worker._pid_alive(999999), "pid mort reconnu")
    check(not worker._is_run_process(os.getpid(), 424242),
          "un pid recyclé n'est pas pris pour l'agent du run")
    check(worker._started_epoch("2026-11-13T15:54:43+01:00") > 0, "started_at converti")
    check(worker._started_epoch(None) > 0, "started_at absent : pas d'exception")


def test_worker_recover_marks_interrupted():
    """Agent mort pendant le restart → `interrupted`, pas `failed` : relançable."""
    import worker

    oid, _ = db.upsert_offer({"url": "http://job/interrupted", "title": "Interrompu"})
    with db.conn() as c:
        rid = c.execute(
            "INSERT INTO runs (offer_id, state, pid, started_at, created_at) VALUES (?,?,?,?,?)",
            (oid, "running", 999999, db.now(), db.now()),
        ).lastrowid
    worker.recover()
    with db.conn() as c:
        row = dict(c.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
    check(row["state"] == "interrupted", f"run marqué {row['state']}")
    check("redémarrage" in (row["error"] or ""), "la cause est écrite sur le run")
    check(row["log_path"], "le log reste accessible après coup")


def test_worker_recover_adopts_written_manifest():
    """Manifest déjà écrit pendant le restart → run clôturé `done`, pas relancé."""
    import shutil

    import worker

    oid, _ = db.upsert_offer({"url": "http://job/adopt", "title": "Adopté",
                              "company": "ACME"})
    with db.conn() as c:
        rid = c.execute(
            "INSERT INTO runs (offer_id, state, started_at, created_at) VALUES (?,?,?,?)",
            (oid, "running", db.now(), db.now()),
        ).lastrowid
    out = config.CV_OUTPUT_DIR / f"adopt_{rid}"
    out.mkdir(parents=True, exist_ok=True)
    try:
        (out / "cv_acme.pdf").write_bytes(b"%PDF-1.4")
        (out / "manifest.json").write_text(json.dumps(
            {"status": "ok", "files": {"cv_pdf": "cv_acme.pdf"}}), encoding="utf-8")
        config.PROMPT_DIR.mkdir(parents=True, exist_ok=True)
        (config.PROMPT_DIR / f"run_{rid}.txt").write_text(
            f"- Dossier de sortie obligatoire : {out}\n", encoding="utf-8")
        worker.recover()
        with db.conn() as c:
            row = dict(c.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone())
        check(row["state"] == "done", f"run clôturé sans relance ({row['state']})")
        check(json.loads(row["files"] or "{}").get("cv_pdf") == "cv_acme.pdf",
              "le PDF est rattaché au run")
        check(row["finished_at"], "le run a une date de fin")
    finally:
        shutil.rmtree(out, ignore_errors=True)


def test_new_offers_sort_assets():
    """La vue Nouvelles sait s'ordonner par date d'arrivée, sans écriture."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    new_view = js.split("function renderNew")[1].split("function renderPipeline")[0]
    sorter = js.split("const NEW_SORT_LABELS")[1].split("function renderNew")[0]

    check('id="sortNew"' in html, "index.html porte le sélecteur d'ordre")
    check('value="score"' in html and 'value="date"' in html,
          "les deux ordres sont proposés : score et date")
    check('jobhunter.newSort' in js, "le choix est mémorisé")
    check("=== 'date' ? 'date' : 'score'" in js,
          "un ordre inconnu retombe sur le score")
    check("sortNewOffers(" in new_view, "renderNew passe par le tri")
    check("found_at" in sorter, "le tri par date lit found_at")
    check("byDate(a, b) || byScore(a, b) || byId(a, b)" in sorter,
          "date : départage score puis id (même horodatage à la seconde)")
    check("byScore(a, b) || byDate(a, b) || byId(a, b)" in sorter,
          "score : départage date puis id")
    check("mode === 'date'" in sorter and "score" in sorter,
          "le mode par défaut reste le score")
    check("items.slice().sort(cmp)" in sorter, "le tri ne modifie pas la liste reçue")
    check("NEW_SORT_LABELS" in new_view, "le texte d'aide annonce l'ordre courant")
    check("/api/offers" not in sorter and "fetch(" not in sorter,
          "tri client : aucune requête")
    check("$('#sortNew').onchange" in js, "le sélecteur est câblé")


def test_reference_cv():
    """CV de référence : résolution des fichiers de master/out/ et garde-fous."""
    import files as docfiles

    root = Path(tmp) / "master_out"
    root.mkdir(parents=True, exist_ok=True)
    check(docfiles.reference_docs(root) == [], "dossier vide → aucun format")
    check(docfiles.reference_doc(root, "cv_pdf") is None, "PDF absent → None")
    check(docfiles.reference_doc(root, "inconnu") is None, "type inconnu refusé")
    check(docfiles.reference_docs(Path(tmp) / "nope") == [],
          "dossier absent → liste vide, le hub tourne sans cv-tailor")

    pdf = root / "CV_Paul_Nougarède_detail_FR.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    docx = root / "CV_Paul_Nougarède_detail_FR.docx"
    docx.write_bytes(b"PK")
    (root / "notes.txt").write_text("x", encoding="utf-8")

    check(docfiles.reference_doc(root, "cv_pdf") == pdf.resolve(), "PDF résolu")
    check(docfiles.reference_doc(root, "cv_docx") == docx.resolve(), "Word résolu")
    docs = docfiles.reference_docs(root)
    check([d["kind"] for d in docs] == ["cv_pdf", "cv_docx"], f"les deux formats : {docs}")
    check([d["filename"] for d in docs] == [pdf.name, docx.name],
          "le nom d'origine est conservé (téléchargement parlant)")
    check(docs[0]["size"] == len(b"%PDF-1.4"), "taille annoncée = taille du fichier")
    check(all("label" in d and "ext" in d for d in docs), "chaque entrée porte son libellé et son extension")

    newer = root / "CV_Paul_Nougarède_detail_FR_v2.pdf"
    newer.write_bytes(b"%PDF-1.5")
    stamp = time.time() + 5
    os.utime(newer, (stamp, stamp))
    check(docfiles.reference_doc(root, "cv_pdf") == newer.resolve(),
          "le rendu le plus récent est servi")

    outside = Path(tmp) / "ailleurs.pdf"
    outside.write_bytes(b"%PDF-1.6")
    (root / "evil.pdf").symlink_to(outside)
    got = docfiles.reference_doc(root, "cv_pdf")
    check(got is None or got.is_relative_to(root.resolve()),
          "un lien qui sort du dossier n'est jamais servi")
    (root / "evil.pdf").unlink()


def test_reference_cv_assets():
    """Le bouton du CV de référence est câblé côté écran et côté API."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
    app_src = (ROOT / "app.py").read_text(encoding="utf-8")

    check('id="refCvBox"' in html, "l'en-tête porte la boîte du CV de référence")
    check("hidden" in html.split('id="refCvBox"')[0].split("<")[-1] + html.split('id="refCvBox"')[1].split(">")[0],
          "elle est masquée par défaut (aucun fichier annoncé)")
    check('id="refCvMenu"' in html, "le menu qui liste les formats existe")
    check("summary" in html and "CV ⤓" in html, "le bouton s'appelle CV ⤓")

    check("fetch('/api/reference-cv')" in js, "l'écran interroge la liste des formats")
    check("/api/reference-cv/${encodeURIComponent(f.kind)}" in js,
          "le téléchargement passe par la route dédiée")
    check('download="${f.filename}"' in js, "le nom de fichier est forcé au téléchargement")
    check("box.hidden = true" in js, "aucun fichier → bouton masqué (pas de bouton mort)")
    check("loadReferenceCv()" in js.split("state.tabs = loadTabs()")[1],
          "le chargement est déclenché au démarrage")

    check(".refcv-menu" in css, "le menu est mis en forme dans la charte")
    check("position: absolute" in css.split(".refcv-menu {")[1].split("}")[0],
          "grand écran : le menu se superpose au board au lieu de pousser l'en-tête")

    check('@app.get("/api/reference-cv")' in app_src, "route de liste exposée")
    check('@app.get("/api/reference-cv/{kind}")' in app_src, "route de téléchargement exposée")
    check("reference_doc(CV_MASTER, kind)" in app_src, "le téléchargement passe par le garde-fou de files.py")

def test_phone_layout_and_download_assets():
    """Sur téléphone : fichiers lisibles, menu contenu, téléchargement réel.

    Un <a download> seul ne suffit pas : un iPhone en PWA plein écran affiche le
    PDF et n'offre aucune sauvegarde. Les liens passent par downloadDoc().
    """
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
    mobile = css.split("@media (max-width: 820px)")[1]

    n = js.count('data-download=')
    check(n >= 3, f"les trois familles de liens de document passent par le gestionnaire ({n})")
    check('href="/api/offers/${o.id}/doc/${d.kind}"\n         data-download' in js,
          "lien du panneau Documents")
    check("data-download=\"${esc((run.files || {})[k] || '')}\"" in js,
          "liens de la boîte Génération")
    check('data-download="${esc(f.filename)}"' in js, "lien du CV de référence")

    check("function downloadDoc(url, fallbackName)" in js, "le téléchargement a un gestionnaire unique")
    check("filenameFromDisposition" in js, "le nom de fichier se replie sur Content-Disposition")
    check("window.navigator.standalone === true" in js and "navigator.canShare" in js,
          "iPhone en PWA : partage natif, seule écriture réelle sur l'appareil")
    check("URL.createObjectURL(blob)" in js and "a.download = name" in js,
          "ailleurs : ancre blob + download")
    check("URL.revokeObjectURL(href)" in js, "l'URL objet est libérée")
    check("document.addEventListener('click'" in js and "a[data-download]" in js,
          "la délégation intercepte les liens de document")
    check("if (box) box.open = false" in js, "le menu se referme après le clic")

    check(".doc .name { flex-basis: 100%; order: 0;" in mobile,
          "mobile : le nom du fichier passe au-dessus de ses boutons")
    check(".doc .ext { order: 1; }" in mobile and ".doc .btn { order: 3; }" in mobile,
          "mobile : métadonnées et boutons restent groupés sous le nom")
    check(".detail-actions > :last-child { grid-column: 1 / -1; }" in mobile,
          "mobile : le bouton « offre » occupe la ligne au lieu d'une colonne vide")
    check(".refcv-menu {\n    position: static;" in mobile,
          "mobile : le menu CV cesse d'être positionné hors écran")
    check(".refcv[open] { flex-basis: 100%; order: 10; }" in mobile,
          "mobile : le menu ouvert prend sa propre ligne dans l'en-tête")
    check("min-width: 258px" in css, "le menu garde sa largeur sur grand écran")


def test_ft_late_result():
    """Un run hors budget qui dépose son JSON ensuite compte comme réussi."""
    import threading

    import ftdemarches as ft

    out = Path(tempfile.mkdtemp(prefix="ftlate_")) / "offer_999.json"

    # Rien déposé : échec, mais la note dit de vérifier le journal.
    check(ft.wait_for_result(out, grace=0.2, step=0.05) is None,
          "aucun résultat déposé : pas de faux succès")
    # JSON tronqué (agent encore en train d'écrire) : ne compte pas.
    out.write_text('{"status": "ok", "demarches": ["Resp', encoding="utf-8")
    check(ft.wait_for_result(out, grace=0.2, step=0.05) is None,
          "un JSON incomplet n'est pas pris pour un résultat")
    out.unlink()

    failed = ft.timeout_result(None, "timeout après 1020s")
    check(failed["status"] == "failed" and failed["late"], "hors budget sans JSON : échec")
    check("journal" in failed["note"],
          "la note demande de vérifier le journal avant de relancer")

    # Résultat déposé après la coupure : le statut de l'agent est repris.
    payload = {"status": "ok", "demarches": ["Réponse à l'offre de Gradium"],
               "skipped": [], "note": "trois démarches créées"}

    def _write():
        time.sleep(0.3)
        out.write_text(json.dumps(payload), encoding="utf-8")

    writer = threading.Thread(target=_write)
    writer.start()
    got = ft.wait_for_result(out, grace=5, step=0.05)
    writer.join()
    check(got and got["status"] == "ok" and got["demarches"], "JSON tardif exploité")

    late = ft.timeout_result(got, "timeout après 1020s")
    check(late["status"] == "ok" and late["late"], "le succès hors budget est conservé")
    check("après la coupure" in late["note"] and "trois démarches" in late["note"],
          "la note garde celle de l'agent et ajoute le hors-budget")


if __name__ == "__main__":
    for fn in (test_schema, test_norm_variants, test_upsert_dedup, test_status_flow,
               test_inbox_ingest, test_tombstone, test_delete_offer, test_file_guard,
               test_pwa_icons, test_branding, test_theme_assets, test_detail_view_assets,
               test_doc_helpers, test_offer_payload, test_apply_schema_and_enqueue,
               test_linkhunt_result, test_linkhunt_prompt_and_command,
               test_apply_trigger_and_manual_override, test_config_paths,
               test_prompt_paths, test_health_redaction, test_worker_command,
               test_liveness_classify, test_liveness_closed_page, test_url_state_migration,
               test_check_alive_endpoint_offline, test_shortlist_check_column,
               test_shortlist_check_assets, test_gone_offers_hidden,
               test_stale_offers_hidden, test_ft_payload_and_message,
               test_ft_reply_and_fail_closed, test_ft_prompt_and_command,
               test_ft_trigger_on_applied, test_ft_detail_panel_assets,
               test_ft_payload_exposed, test_run_pid_column, test_next_queued_run_serialised,
               test_tailor_menu_rules, test_tailor_flags_rules, test_enqueue_documents, test_prompt_states_documents,
               test_cv_title, test_clone_requires_cv_only, test_clone_builds_when_no_gap,
               test_run_one_uses_clone_without_agent,
               test_research_shown_for_another_offer_of_same_company,
               test_static_assets_revalidate, test_reference_cv_one_page_variant,
               test_worker_pid_helpers, test_worker_recover_marks_interrupted,
               test_worker_recover_adopts_written_manifest,
               test_new_offers_sort_assets, test_reference_cv,
               test_reference_cv_assets, test_phone_layout_and_download_assets,
               test_ft_late_result):
        fn()
    print(f"\nALL TESTS PASSED ({PASS} vérifications)")
