"""Notebooks Jupyter (.ipynb) du coffre, pour l'atelier C++.

Un notebook déposé dans le coffre devient une page « cahier » (/cahier/<chemin>) :
découpé en étapes (une leçon ou un exercice par écran, comme l'Atelier du tutoriel
C++), avec ses cellules de code modifiables et exécutables (wiki/atelier.py).

Le fichier du coffre n'est jamais modifié : ce que chaque compte écrit (code, réponses
✍️, dernières sorties) est gardé à part (ReponseCellule), et « Télécharger » rend le
notebook avec ces réponses.

Sorties des cellules : une liste d'événements, la même pour les sorties enregistrées
dans le notebook et celles d'un programme lancé depuis le site :
    {"t": "stdout" | "stderr" | "stdin", "x": texte}
    {"t": "carte", "md": Markdown}          message (vérification, progression...)
    {"t": "html", "html": HTML}             nettoyé à l'affichage
    {"t": "image", "mime": "image/png", "data": base64, "nom": "x.png"}
    {"t": "erreur", "titre": "Compilation impossible.", "x": détail}
"""

import copy
import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .render import Renderer, sanitize
from .vault import Attachment, Note, map_outside_code

TAILLE_MAX = 30_000_000  # octets : un notebook plus gros n'est pas ouvert
TEXTE_MAX = 200_000  # caractères de sortie gardés par cellule
IMAGES_OCTETS_MAX = 3_000_000  # images (base64) gardées par cellule

TITRE = re.compile(r"\A\s*(#{1,2} .+|### .*Exercice.*)")
EXERCICE_NUMERO = re.compile(r"### Exercice (\S+)")
TUTORIEL = re.compile(r"^### Exercice \d+\.\d+", re.M)  # exercices numérotés « 1.3 »
EXERCICE_TD = re.compile(r"#+ .*(Exercice \d|Question)")
SQUELETTE = "// À toi de jouer !"
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class CahierInvalide(Exception):
    """Fichier .ipynb illisible."""


def nu(titre):
    """Texte d'un titre Markdown, sans sa mise en forme."""
    return re.sub(r"\s+", " ", re.sub(r"^#+ |[`*]|\b__?|__?\b", "", titre)).strip(" :")


def texte(valeur):
    """Les notebooks rangent les textes en chaîne ou en liste de lignes."""
    if isinstance(valeur, list):
        return "".join(str(v) for v in valeur)
    return valeur if isinstance(valeur, str) else ""


def est_reponse(source):
    """Cellule Markdown à remplir par l'élève (« ✍️ Ma réponse... »)."""
    return source.lstrip().startswith("✍")


def est_bilan(cellule):
    """Cellule « //@ bilan 1.3 » du tutoriel : remplacée par les boutons du bas de l'étape."""
    return cellule["id"].startswith("bilan-") and cellule["type"] == "code"


@dataclass
class Cahier:
    chemin: str  # chemin dans le coffre (casse d'origine)
    titre: str
    noyau: str  # nom du noyau Jupyter (kernelspec)
    langage: str
    mode: str  # "programmes" (C++ : une cellule = un programme), "interprete" (xeus-cpp), "lecture"
    numerote: bool  # exercices numérotés comme le tutoriel (« ### Exercice 1.3 »)
    metadonnees: dict
    cellules: list = field(default_factory=list)  # {id, type, source, sorties, compteur}
    etapes: list = field(default_factory=list)  # {id, titre, exercice, cellules: [cellule]}

    @property
    def dossier(self):
        parent = PurePosixPath(self.chemin).parent
        return "" if str(parent) == "." else str(parent)

    @property
    def executable(self):
        return self.mode in ("programmes", "interprete")

    def cellule(self, identifiant):
        return next((c for c in self.cellules if c["id"] == identifiant), None)

    def exercices(self):
        """[(exercice, titre, id de l'étape)] dans l'ordre du notebook."""
        return [(e["exercice"], e["titre"], e["id"]) for e in self.etapes if e["exercice"]]


def mode_du_noyau(noyau, langage):
    if noyau.startswith("xcpp"):
        return "interprete"
    if noyau == "cpp20-programmes" or langage in ("c++", "cpp"):
        return "programmes"
    return "lecture"


def lire_json(chemin):
    try:
        if chemin.stat().st_size > TAILLE_MAX:
            raise CahierInvalide("Notebook trop gros pour être ouvert ici.")
        nb = json.loads(chemin.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise CahierInvalide(f"Notebook illisible : {e}") from e
    if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
        raise CahierInvalide("Ce fichier n'est pas un notebook Jupyter.")
    return nb


def identifiants(nb):
    """Identifiant de chaque cellule ; les anciens notebooks (nbformat < 4.5) n'en ont pas."""
    vus, ids = set(), []
    for i, c in enumerate(nb["cells"]):
        ident = c.get("id") if isinstance(c, dict) else None
        if not isinstance(ident, str) or not re.fullmatch(r"[\w-]{1,64}", ident) or ident in vus:
            ident = f"cellule-{i}"
        vus.add(ident)
        ids.append(ident)
    return ids


def analyser(chemin, nb):
    meta = nb.get("metadata") if isinstance(nb.get("metadata"), dict) else {}
    spec = meta.get("kernelspec") if isinstance(meta.get("kernelspec"), dict) else {}
    infos = meta.get("language_info") if isinstance(meta.get("language_info"), dict) else {}
    noyau = str(spec.get("name") or "")
    langage = str(spec.get("language") or infos.get("name") or "").lower()
    cellules = []
    for c, ident in zip(nb["cells"], identifiants(nb)):
        if not isinstance(c, dict):
            continue
        genre = c.get("cell_type") if c.get("cell_type") in ("markdown", "code", "raw") else "raw"
        cellule = {"id": ident, "type": genre, "source": texte(c.get("source"))}
        if genre == "code":
            cellule["sorties"] = depuis_notebook(c.get("outputs"))
        elif genre == "markdown" and isinstance(c.get("attachments"), dict):
            cellule["pieces"] = c["attachments"]
        cellules.append(cellule)
    numerote = any(c["type"] == "markdown" and TUTORIEL.search(c["source"]) for c in cellules)
    cahier = Cahier(chemin=chemin, titre=titre_cahier(cellules, chemin), noyau=noyau, langage=langage,
                    mode=mode_du_noyau(noyau, langage), numerote=numerote, metadonnees=meta, cellules=cellules)
    cahier.etapes = etapes(cahier)
    return cahier


def titre_etape(source):
    lignes = [l for l in source.strip().split("\n") if l.strip()]
    if not lignes:
        return "Début"
    titre = nu(lignes[0])
    if titre == "Question" and len(lignes) > 1:
        suite = nu(lignes[1])
        titre = suite if len(suite) <= 70 else suite[:68].rsplit(" ", 1)[0] + "…"
    return titre[:120] or "Sans titre"


def titre_cahier(cellules, chemin):
    """Dernier titre des premières lignes : « OUTILS… / TD 1 : … » donne « TD 1 : … »."""
    tete = []
    premiere = next((c for c in cellules if c["type"] == "markdown"), None)
    for ligne in (premiere["source"] if premiere else "").split("\n"):
        if ligne.startswith("#"):
            tete.append(nu(ligne))
        elif ligne.strip():
            break
    return (tete[-1] if tete and tete[-1] else PurePosixPath(chemin).stem)[:200]


def etapes(cahier):
    """Découpe le notebook en étapes : une leçon ou un exercice par écran."""
    resultat = []
    for c in cahier.cellules:
        if not resultat or (c["type"] == "markdown" and TITRE.match(c["source"])):
            exercice = None
            titre = titre_etape(c["source"]) if c["type"] == "markdown" else "Début"
            source = c["source"].strip()
            if cahier.numerote:
                if m := EXERCICE_NUMERO.match(source):
                    exercice = m[1].rstrip(" :—-")[:100]
            elif c["type"] == "markdown" and EXERCICE_TD.match(source):
                exercice = c["id"]
            resultat.append({"id": c["id"], "titre": titre, "exercice": exercice, "cellules": []})
        resultat[-1]["cellules"].append(c)
    if len(resultat) > 1 and resultat[0]["titre"] in cahier.titre:
        resultat[0]["titre"] = "Introduction"
    # Un titre seul (« ## Exercices ») n'est pas une étape : il rejoint la suivante.
    for e, suivante in zip(resultat, resultat[1:]):
        if len(e["cellules"]) == 1 and "\n" not in e["cellules"][0]["source"].strip() and not e["exercice"]:
            suivante["cellules"][:0] = e["cellules"]
            e["cellules"] = []
    gardees = [e for e in resultat if e["cellules"]]
    # Deux exercices de même numéro : le second garde son identifiant de cellule.
    vus = set()
    for e in gardees:
        if e["exercice"] in vus:
            e["exercice"] = e["id"]
        if e["exercice"]:
            vus.add(e["exercice"])
    return gardees


# --- Lecture, avec cache -------------------------------------------------------

_verrou = threading.Lock()
_lus = OrderedDict()  # (chemin absolu, date, taille) -> Cahier


def charger(vault, chemin):
    """Le Cahier du notebook ``chemin`` (chemin dans le coffre), ou None s'il n'existe pas."""
    piece = vault.attachments.get(str(chemin).lower())
    if not isinstance(piece, Attachment) or piece.suffix != ".ipynb":
        return None
    complet = (vault.root / piece.path).resolve()
    if not complet.is_relative_to(vault.root.resolve()) or not complet.is_file():
        return None
    s = complet.stat()
    cle = (str(complet), s.st_mtime_ns, s.st_size)
    with _verrou:
        if cle in _lus:
            _lus.move_to_end(cle)
            return _lus[cle]
    cahier = analyser(str(piece.path), lire_json(complet))
    with _verrou:
        _lus[cle] = cahier
        while len(_lus) > 48:
            _lus.popitem(last=False)
    return cahier


def notebooks(vault, dossier=None):
    """Pièces jointes .ipynb du coffre (d'un seul dossier si ``dossier`` est donné)."""
    trouves = [a for a in vault.attachments.values() if a.suffix == ".ipynb"]
    if dossier is not None:
        trouves = [a for a in trouves if (str(a.path.parent) if a.path.parent.parts else "") == dossier]
    return sorted(trouves, key=lambda a: str(a.path).lower())


def catalogue(vault, dossier):
    """Exercices numérotés des notebooks d'un dossier : {numéro: (chemin, titre, étape)}.

    Comme dans le tutoriel, ``//@ fait 1.3`` ou ``//@ verifier 1.3`` peut viser un
    exercice d'un autre chapitre du même dossier."""
    trouves = {}
    for piece in notebooks(vault, dossier):
        try:
            cahier = charger(vault, str(piece.path))
        except CahierInvalide:
            continue
        if cahier is None or not cahier.numerote:
            continue
        for numero, titre, etape in cahier.exercices():
            trouves.setdefault(numero, (cahier.chemin, titre, etape))
    return trouves


def trouver_exercice(vault, cahier, numero):
    """(chemin du notebook, numéro) de l'exercice ``numero`` vu depuis ``cahier``, ou None."""
    for exercice, _, _ in cahier.exercices():
        if exercice == numero:
            return cahier.chemin, numero
    if cahier.numerote:
        trouve = catalogue(vault, cahier.dossier).get(numero)
        if trouve:
            return trouve[0], numero
    return None


# --- Corrigés (sorties attendues des exercices) ----------------------------------

_corriges = {}  # (chemin, date, taille) -> dict


def _lire_corriges(chemin):
    try:
        s = chemin.stat()
        cle = (str(chemin), s.st_mtime_ns, s.st_size)
        if cle not in _corriges:
            donnees = json.loads(chemin.read_text(encoding="utf-8"))
            valides = {}
            if isinstance(donnees, dict):
                for numero, c in donnees.items():
                    essais = c.get("essais") if isinstance(c, dict) else None
                    if isinstance(essais, list) and essais and all(isinstance(e, dict) for e in essais):
                        valides[str(numero)] = {
                            "stable": bool(c.get("stable", True)),
                            "essais": [{"entree": e.get("entree") if isinstance(e.get("entree"), str) else None,
                                        "sortie": e.get("sortie") if isinstance(e.get("sortie"), str) else None}
                                       for e in essais[:20]],
                        }
            if len(_corriges) > 16:
                _corriges.clear()
            _corriges[cle] = valides
        return _corriges[cle]
    except (OSError, ValueError):
        return {}


def corriges(vault, cahier):
    """Corrigés de l'exercice : fichier corriges.json du dossier du notebook, d'un de ses
    sous-dossiers (outils/jupyter/kernels/... dans le tutoriel C++) ou d'un dossier parent.
    Les métadonnées du notebook peuvent aussi nommer le fichier : {"atelier": {"corriges": "..."}}."""
    candidats = []
    nomme = cahier.metadonnees.get("atelier", {}).get("corriges") if isinstance(
        cahier.metadonnees.get("atelier"), dict) else None
    if isinstance(nomme, str):
        candidats.append(PurePosixPath(cahier.dossier, nomme).as_posix())
    dossier = cahier.dossier
    candidats.append(f"{dossier}/corriges.json" if dossier else "corriges.json")
    prefixe = f"{dossier}/".lower() if dossier else ""
    dessous = sorted((a for cle, a in vault.attachments.items()
                      if cle.startswith(prefixe) and a.name.lower() == "corriges.json"),
                     key=lambda a: (len(a.path.parts), str(a.path).lower()))
    candidats += [str(a.path) for a in dessous]
    parent = PurePosixPath(dossier)
    while parent.parts:
        parent = parent.parent
        candidats.append(PurePosixPath(parent, "corriges.json").as_posix().lstrip("./") or "corriges.json")
    racine = vault.root.resolve()
    for candidat in dict.fromkeys(candidats):
        piece = vault.attachments.get(candidat.lower())
        if piece is None:
            continue
        complet = (vault.root / piece.path).resolve()
        if complet.is_relative_to(racine):
            trouves = _lire_corriges(complet)
            if trouves:
                return trouves
    return {}


# --- Sorties -------------------------------------------------------------------

def depuis_notebook(sorties):
    """Sorties enregistrées dans un notebook (nbformat) -> événements de l'atelier."""
    evenements = []
    for s in sorties if isinstance(sorties, list) else []:
        if not isinstance(s, dict):
            continue
        genre = s.get("output_type")
        if genre == "stream":
            flux = "stderr" if s.get("name") == "stderr" else "stdout"
            evenements.append({"t": flux, "x": ANSI.sub("", texte(s.get("text")))})
        elif genre == "error":
            trace = ANSI.sub("", "\n".join(str(l) for l in s.get("traceback") or []))
            titre, detail = str(s.get("ename") or "Erreur"), str(s.get("evalue") or "")
            if trace.startswith(titre):
                trace = trace[len(titre):].strip()
            evenements.append({"t": "erreur", "titre": titre, "x": detail if not trace else trace})
        elif genre in ("display_data", "execute_result"):
            donnees = s.get("data") if isinstance(s.get("data"), dict) else {}
            meta = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
            nom = ""
            if isinstance(meta.get("atelier"), dict):
                nom = str(meta["atelier"].get("titre") or "")
            for mime in ("image/png", "image/jpeg"):
                if mime in donnees:
                    evenements.append({"t": "image", "mime": mime, "data": re.sub(r"\s", "", texte(donnees[mime])),
                                       "nom": nom or texte(donnees.get("text/plain"))[:200]})
                    break
            else:
                if "text/html" in donnees:
                    evenements.append({"t": "html", "html": texte(donnees["text/html"])})
                elif "text/markdown" in donnees:
                    evenements.append({"t": "carte", "md": texte(donnees["text/markdown"])})
                elif "text/plain" in donnees:
                    evenements.append({"t": "stdout", "x": ANSI.sub("", texte(donnees["text/plain"])) + "\n"})
    return limiter(evenements)


def limiter(evenements):
    """Fusionne les morceaux de texte qui se suivent et borne la taille gardée."""
    resultat, caracteres, images, coupe = [], 0, 0, False
    for e in evenements:
        if not isinstance(e, dict) or e.get("t") not in ("stdout", "stderr", "stdin", "carte", "html", "image", "erreur"):
            continue
        e = dict(e)
        if e["t"] == "image":
            taille = len(e.get("data") or "")
            if images + taille > IMAGES_OCTETS_MAX:
                e = {"t": "stderr", "x": f"(image {e.get('nom') or ''} non gardée : trop lourde)\n"}
            else:
                images += taille
        if e["t"] != "image":
            for cle in ("x", "md", "html"):
                if cle in e:
                    e[cle] = str(e[cle])
                    if caracteres + len(e[cle]) > TEXTE_MAX:
                        e[cle] = e[cle][:max(0, TEXTE_MAX - caracteres)]
                        coupe = True
                    caracteres += len(e[cle])
        precedent = resultat[-1] if resultat else None
        if precedent and e["t"] in ("stdout", "stderr") and precedent["t"] == e["t"]:
            precedent["x"] += e["x"]
        elif e["t"] == "image" or any(e.get(k) for k in ("x", "md", "html", "titre")):
            resultat.append(e)
        if coupe:
            resultat.append({"t": "stderr", "x": "\n… (suite coupée)\n"})
            break
    return resultat


def note_fictive(chemin):
    """Les liens d'un notebook se résolvent depuis son dossier, comme ceux d'une note."""
    return Note(PurePosixPath(chemin), 0.0, {}, "")


def preparer_markdown(source):
    # Jupyter lit le Markdown à l'intérieur de <details> ; Python-Markdown seulement avec markdown="1".
    return map_outside_code(source, lambda s: re.sub(r"<details(?![^>]*\bmarkdown=)", '<details markdown="1"', s))


def rendre_markdown(vault, chemin, source):
    return Renderer(vault, note_fictive(chemin)).convert(preparer_markdown(source))


REPONSE_MAX = 20_000  # caractères d'une réponse rédigée (cellule ✍️)
# Python-Markdown met un temps quadratique sur de longues suites de [ ou de ` : au-delà de
# quelques centaines, ils sont affichés tels quels (réponse piégée qui bloquerait le serveur).
_PIEGES = (("[", "&#91;"), ("`", "&#96;"))


def rendre_reponse(vault, chemin, source):
    """HTML d'une réponse rédigée par un compte (cellule ✍️), gardé tant que le coffre ne change pas."""
    cache = vault.__dict__.setdefault("_reponses_rendues", {})
    cle = (chemin, source)
    if cle not in cache:
        texte = source
        for caractere, entite in _PIEGES:
            if texte.count(caractere) > 300:
                texte = texte.replace(caractere, entite)
        if len(cache) > 500:
            cache.clear()
        cache[cle] = rendre_markdown(vault, chemin, texte)
    return cache[cle]


def pour_affichage(vault, chemin, evenements):
    """Événements prêts pour la page : Markdown rendu, HTML nettoyé."""
    sortie = []
    for e in evenements or []:
        if e.get("t") == "carte":
            sortie.append({"t": "carte", "html": rendre_markdown(vault, chemin, e.get("md", ""))})
        elif e.get("t") == "html":
            sortie.append({"t": "html", "html": sanitize(e.get("html", ""))})
        elif e.get("t") == "image":
            if e.get("mime") in ("image/png", "image/jpeg") and re.fullmatch(r"[A-Za-z0-9+/=]*", e.get("data") or ""):
                sortie.append({"t": "image", "mime": e["mime"], "data": e["data"], "nom": str(e.get("nom") or "")})
        elif e.get("t") in ("stdout", "stderr", "stdin", "erreur"):
            sortie.append({k: str(v) for k, v in e.items() if k in ("t", "x", "titre")})
    return sortie


def vers_notebook(evenements):
    """Événements -> sorties nbformat (pour le notebook téléchargé)."""
    sorties = []
    for e in evenements or []:
        t = e.get("t")
        if t in ("stdout", "stdin", "stderr"):
            nom = "stderr" if t == "stderr" else "stdout"
            if sorties and sorties[-1].get("output_type") == "stream" and sorties[-1]["name"] == nom:
                sorties[-1]["text"] += e.get("x", "")
            else:
                sorties.append({"output_type": "stream", "name": nom, "text": e.get("x", "")})
        elif t == "carte":
            sorties.append({"output_type": "display_data", "metadata": {},
                            "data": {"text/markdown": e.get("md", ""), "text/plain": e.get("md", "")}})
        elif t == "html":
            sorties.append({"output_type": "display_data", "metadata": {}, "data": {"text/html": e.get("html", "")}})
        elif t == "image":
            sorties.append({"output_type": "display_data", "metadata": {"atelier": {"titre": e.get("nom", "")}},
                            "data": {e.get("mime", "image/png"): e.get("data", ""), "text/plain": e.get("nom", "")}})
        elif t == "erreur":
            sorties.append({"output_type": "error", "ename": e.get("titre", "Erreur"), "evalue": e.get("x", ""),
                            "traceback": [f"{e.get('titre', 'Erreur')} {e.get('x', '')}".rstrip()]})
    return sorties


def exporter(chemin_complet, cahier, reponses):
    """Le notebook du coffre, avec les réponses d'un compte ({id: ReponseCellule})."""
    nb = lire_json(Path(chemin_complet))
    nb = copy.deepcopy(nb)
    for c, ident in zip(nb["cells"], identifiants(nb)):
        r = reponses.get(ident)
        if r is None or not isinstance(c, dict):
            continue
        c["source"] = r.source
        if c.get("cell_type") == "code" and r.sorties is not None:
            c["outputs"] = vers_notebook(r.sorties)
            c["execution_count"] = None
    return json.dumps(nb, ensure_ascii=False, indent=1) + "\n"
