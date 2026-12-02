"""Fichiers produits par un run de cv-tailor : nommage lisible et garde-fous.

Aucun accès SQLite ici : `app.py` résout le run, ce module décide quel fichier
est servable, sous quel nom, et lit la recherche entreprise. Tout passe par un
chemin résolu et vérifié — un path venu de la base ne doit jamais sortir de
`output/`.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

# kind -> (libellé affiché, extension, préfixe du nom de fichier)
DOC_KINDS = {
    "cv_pdf": ("CV", "pdf", "CV"),
    "lm_pdf": ("Lettre", "pdf", "Lettre"),
    "cv_docx": ("CV (Word)", "docx", "CV"),
    "lm_docx": ("Lettre (Word)", "docx", "Lettre"),
}

RESEARCH_NAME = "company_research.md"
RESEARCH_MAX = 200_000  # au-delà, on tronque : le hub ne rend pas un roman

# CV de référence : les deux formats du CV maître, servis depuis `master/out/`.
# Distincts de DOC_KINDS, qui décrit les pièces d'une candidature donnée.
# kind -> (libellé, extension, mots que le nom du fichier doit contenir)
# Trois CV coexistent dans master/out : le détaillé (plusieurs pages) et le
# complet tenant sur une page, en français et en anglais. Les reconnaître par
# leur nom évite de dépendre du fichier le plus récent, qui change à chaque
# rendu et masquerait les autres.
REFERENCE_KINDS = {
    "cv_pdf": ("CV détaillé (PDF)", "pdf", ("detail",)),
    "cv_docx": ("CV détaillé (Word)", "docx", ("detail",)),
    "cv1_pdf": ("CV complet 1 page (PDF)", "pdf", ("1page", "fr")),
    "cv1_docx": ("CV complet 1 page (Word)", "docx", ("1page", "fr")),
    "cv1e_pdf": ("CV complet 1 page anglais (PDF)", "pdf", ("1page", "en")),
    "cv1e_docx": ("CV complet 1 page anglais (Word)", "docx", ("1page", "en")),
}


def slug(value: str | None, maxlen: int = 40) -> str:
    """ASCII, sans accent ni espace : un nom de fichier qui survit à un Mac."""
    s = unicodedata.normalize("NFKD", str(value or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")
    return (s[:maxlen].rstrip("-")) or "offre"


def doc_filename(kind: str, company: str | None, day: str | None) -> str:
    """Nom téléchargé, parlant dans ~/Downloads : `CV_Groupe-VYV_2026-10-30.pdf`."""
    if kind not in DOC_KINDS:
        raise ValueError(f"type de document inconnu: {kind}")
    _, ext, short = DOC_KINDS[kind]
    parts = [short, slug(company, 30), (day or "").strip()[:10]]
    return "_".join(p for p in parts if p) + "." + ext


def resolve_doc(out_dir: str | Path | None, files: dict | None,
                kind: str, root: str | Path) -> Path | None:
    """Chemin absolu du document demandé, ou None s'il n'existe pas / sort de root."""
    name = (files or {}).get(kind)
    if not out_dir or not name or kind not in DOC_KINDS:
        return None
    root_p = Path(root).resolve()
    target = (Path(out_dir) / str(name)).resolve()
    if not target.is_relative_to(root_p) or not target.is_file():
        return None
    return target


def documents(out_dir: str | Path | None, files: dict | None,
              company: str | None, day: str | None,
              root: str | Path) -> list[dict]:
    """Liste prête à afficher : un document par fichier réellement présent."""
    out = []
    for kind in DOC_KINDS:
        path = resolve_doc(out_dir, files, kind, root)
        if not path:
            continue
        out.append({
            "kind": kind,
            "label": DOC_KINDS[kind][0],
            "ext": DOC_KINDS[kind][1],
            "filename": doc_filename(kind, company, day),
            "size": path.stat().st_size,
        })
    return out


def _reference_candidate(root: str | Path | None, ext: str,
                         required: tuple[str, ...] = ()) -> Path | None:
    """Fichier du CV maître pour cette extension, ou None.

    Le dossier peut contenir plusieurs rendus (archives, essais) : on prend le
    plus récent, en préférant un nom qui commence par `CV`. Aucun chemin n'est
    déduit de l'extérieur : on ne liste que des enfants directs de `root`.
    """
    if not root:
        return None
    root_p = Path(root).resolve()
    if not root_p.is_dir():
        return None
    try:
        found = [p.resolve() for p in root_p.iterdir()
                 if p.is_file() and p.suffix.lower() == "." + ext]
    except OSError:
        return None
    found = [p for p in found if p.is_relative_to(root_p)]
    if required:
        # Le nom du fichier dit lequel : detail, 1page_fr, 1page_en...
        def words(path: Path) -> set[str]:
            return {w for w in re.split(r"[^a-z0-9]+", path.name.lower()) if w}

        found = [p for p in found if all(w in words(p) for w in required)]
    if not found:
        return None
    cv = [p for p in found if p.name.lower().startswith("cv")]
    pool = cv or found
    return max(pool, key=lambda p: (p.stat().st_mtime, p.name))


def reference_doc(root: str | Path | None, kind: str) -> Path | None:
    """Chemin du CV de référence demandé (`cv_pdf` ou `cv_docx`), ou None."""
    if kind not in REFERENCE_KINDS:
        return None
    label, ext, required = REFERENCE_KINDS[kind]
    return _reference_candidate(root, ext, required)


def reference_docs(root: str | Path | None) -> list[dict]:
    """Formats du CV de référence réellement présents, prêts à afficher."""
    out = []
    for kind, (label, ext, _required) in REFERENCE_KINDS.items():
        path = reference_doc(root, kind)
        if not path:
            continue
        out.append({
            "kind": kind,
            "label": label,
            "ext": ext,
            "filename": path.name,
            "size": path.stat().st_size,
        })
    return out


def read_research(out_dir: str | Path | None, manifest: dict | None,
                  root: str | Path, limit: int = RESEARCH_MAX) -> dict | None:
    """Recherche entreprise du run.

    Le fichier est la source ; le résumé du manifest n'est qu'un repli pour les
    candidatures produites avant `company_research.md`. `kind` le dit à l'UI,
    qui peut alors afficher « résumé » plutôt que de faire croire à un dossier
    complet.
    """
    manifest = manifest or {}
    rel = manifest.get("company_research") or RESEARCH_NAME
    if out_dir:
        root_p = Path(root).resolve()
        target = (Path(out_dir) / str(rel)).resolve()
        if target.is_relative_to(root_p) and target.is_file():
            text = target.read_text(encoding="utf-8", errors="replace")
            return {
                "kind": "file",
                "name": target.name,
                "markdown": text[:limit],
                "truncated": len(text) > limit,
            }
    summary = (manifest.get("company_summary") or "").strip()
    if summary:
        return {"kind": "summary", "name": None, "markdown": summary, "truncated": False}
    return None
