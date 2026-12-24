"""Pages de l'atelier C++ : parcours des notebooks (/atelier/), page d'un notebook
(/cahier/<chemin>) et API utilisée par wiki/static/wiki/atelier.js."""

import json
from pathlib import PurePosixPath
from urllib.parse import urlencode

from django.contrib import messages
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.text import get_valid_filename
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from accounts.roles import is_admin

from . import atelier, cahiers
from .models import ExerciceAtelier, ReponseCellule
from .vault import get_vault
from .vues_communes import _render

ETATS = (ExerciceAtelier.REUSSI, ExerciceAtelier.REVOIR)


def _json(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _erreur(message, status=400):
    return JsonResponse({"error": message}, status=status)


def _cahier(vault, chemin):
    """(Cahier, None) ou (None, réponse d'erreur)."""
    try:
        cahier = cahiers.charger(vault, str(chemin or ""))
    except cahiers.CahierInvalide as e:
        return None, _erreur(str(e), 422)
    if cahier is None:
        return None, _erreur("Notebook introuvable.", 404)
    return cahier, None


def _url_cahier(chemin, etape=None):
    url = reverse("wiki:cahier", args=[chemin])
    return f"{url}#{etape}" if etape else url


# --- Parcours ------------------------------------------------------------------

@never_cache
@require_GET
def accueil(request):
    """Tous les notebooks du coffre, par dossier, avec la progression du compte."""
    vault = get_vault()
    joueur = request.user.get_username()
    fiches, chemins = [], []
    for piece in cahiers.notebooks(vault):
        try:
            cahier = cahiers.charger(vault, str(piece.path))
        except cahiers.CahierInvalide as e:
            fiches.append({"chemin": str(piece.path), "titre": piece.path.stem, "erreur": str(e),
                           "url": _url_cahier(str(piece.path)), "dossier": str(piece.path.parent).strip(".")})
            continue
        if cahier is None:
            continue
        chemins.append(cahier.chemin)
        fiches.append({"cahier": cahier, "chemin": cahier.chemin, "titre": cahier.titre, "url": _url_cahier(cahier.chemin),
                       "dossier": cahier.dossier, "mode": cahier.mode, "langage": _langage(cahier)})
    connus = atelier.etats(joueur, chemins)
    total = reussis = revoir = 0
    a_refaire, suivant = [], None
    for f in fiches:
        cahier = f.pop("cahier", None)
        f["exercices"] = []
        if cahier is None:
            continue
        for numero, titre, etape in cahier.exercices():
            etat = connus.get((cahier.chemin, numero))
            ex = {"numero": numero if cahier.numerote else "", "titre": titre, "etat": etat,
                  "url": _url_cahier(cahier.chemin, etape)}
            f["exercices"].append(ex)
            if etat == ExerciceAtelier.REVOIR:
                a_refaire.append({**ex, "cahier": cahier.titre})
            if cahier.numerote:
                total += 1
                reussis += etat == ExerciceAtelier.REUSSI
                revoir += etat == ExerciceAtelier.REVOIR
                if etat is None and suivant is None:
                    suivant = {**ex, "cahier": cahier.titre}
        f["reussis"] = sum(e["etat"] == ExerciceAtelier.REUSSI for e in f["exercices"])
    groupes = {}
    for f in fiches:
        groupes.setdefault(f["dossier"], []).append(f)
    service = atelier.service()
    return _render(request, vault, "wiki/atelier.html", {
        "groupes": sorted(groupes.items(), key=lambda g: g[0].lower()),
        "total": total, "reussis": reussis, "revoir": revoir, "reste": total - reussis - revoir,
        "a_refaire": a_refaire, "suivant": suivant,
        "peut_executer": service.disponible and atelier.peut_executer(request.user),
        "service": service, "est_admin": is_admin(request.user),
        "dossiers_tutoriel": sorted({f["dossier"] for f in fiches if f.get("exercices") and f["exercices"][0]["numero"]},
                                    key=str.lower),
    })


def _langage(cahier):
    if cahier.mode == "lecture":
        return "Python" if cahier.langage.startswith("python") else (cahier.langage.capitalize() or "Lecture")
    return "C++"


# --- Page d'un notebook ----------------------------------------------------------

def _rendus(vault, cahier):
    """HTML des cellules Markdown, gardé tant que le coffre ne change pas."""
    cache = vault.__dict__.setdefault("_cahiers_rendus", {})
    garde = cache.get(cahier.chemin)
    if garde is None or garde[0] is not cahier:
        garde = cache[cahier.chemin] = (cahier, {c["id"]: cahiers.rendre_markdown(vault, cahier.chemin, c["source"])
                                                 for c in cahier.cellules if c["type"] == "markdown"})
    return garde[1]


def _vue_cellule(vault, cahier, c, reponse, rendus):
    vue = {"id": c["id"], "type": c["type"]}
    if c["type"] == "markdown":
        vue["reponse"] = cahiers.est_reponse(c["source"])
        if reponse is not None and vue["reponse"]:
            vue["source"] = reponse.source
            vue["html"] = cahiers.rendre_reponse(vault, cahier.chemin, reponse.source)
            vue["modifie"] = True
        else:
            vue["html"] = rendus.get(c["id"], "")
            if vue["reponse"]:
                vue["source"] = c["source"]
    elif c["type"] == "code":
        vue["source"] = reponse.source if reponse is not None else c["source"]
        sorties = reponse.sorties if reponse is not None and reponse.sorties is not None else c["sorties"]
        vue["sorties"] = cahiers.pour_affichage(vault, cahier.chemin, sorties)
        vue["modifie"] = reponse is not None
        vue["bilan"] = cahiers.est_bilan(c)
    else:
        vue["source"] = c["source"]
    return vue


@never_cache  # le code enregistré change à chaque frappe : jamais une copie ancienne
@require_GET
def cahier(request, path):
    vault = get_vault()
    try:
        cahier = cahiers.charger(vault, path)
    except cahiers.CahierInvalide as e:
        return _render(request, vault, "wiki/cahier.html", {"erreur": str(e), "chemin": path}, status=422)
    if cahier is None:
        raise Http404("Notebook introuvable")
    joueur = request.user.get_username()
    reponses = {r.cellule: r for r in ReponseCellule.objects.filter(player=joueur, cahier=cahier.chemin)}
    connus = {e: etat for (_, e), etat in atelier.etats(joueur, [cahier.chemin]).items()}
    rendus = _rendus(vault, cahier)
    service = atelier.service()
    executable = cahier.executable and service.disponible and atelier.peut_executer(request.user)
    if not cahier.executable:
        raison = "Ce notebook n'est pas en C++ : il est affiché en lecture seule."
    elif not service.disponible:
        raison = service.raison
    elif not executable:
        raison = "Ton compte ne peut pas exécuter de code : demande à un admin de te l'autoriser (page Utilisateurs)."
    else:
        raison = ""
    donnees = {
        "chemin": cahier.chemin, "titre": cahier.titre, "mode": cahier.mode, "numerote": cahier.numerote,
        "langage": cahier.langage,
        "executable": executable, "raison": raison,
        "etapes": [{"id": e["id"], "titre": e["titre"], "exercice": e["exercice"], "etat": connus.get(e["exercice"]),
                    "cellules": [_vue_cellule(vault, cahier, c, reponses.get(c["id"]), rendus) for c in e["cellules"]]}
                   for e in cahier.etapes],
        "urls": {
            "cellule": reverse("wiki:atelier_cellule"), "executer": reverse("wiki:atelier_executer"),
            "execution": reverse("wiki:atelier_execution", args=["ID"]), "noter": reverse("wiki:atelier_noter"),
            "fichiers": reverse("wiki:atelier_fichiers", args=[cahier.chemin]), "accueil": reverse("wiki:atelier"),
        },
    }
    return _render(request, vault, "wiki/cahier.html", {
        "cahier": cahier, "donnees": donnees,
        "telecharger": reverse("wiki:cahier_telecharger", args=[cahier.chemin]),
        "fichiers": atelier.fichiers_crees(request.user, cahier) if cahier.executable else [],
        "avertissement": service.avertissement if is_admin(request.user) and executable else "",
    })


@require_GET
def telecharger(request, path):
    """Le notebook avec les réponses du compte, à rouvrir dans Jupyter."""
    vault = get_vault()
    cahier, erreur = _cahier(vault, path)
    if erreur:
        raise Http404("Notebook introuvable")
    reponses = {r.cellule: r for r in ReponseCellule.objects.filter(player=request.user.get_username(),
                                                                     cahier=cahier.chemin)}
    contenu = cahiers.exporter(vault.root / cahier.chemin, cahier, reponses)
    reponse = HttpResponse(contenu, content_type="application/x-ipynb+json; charset=utf-8")
    nom = get_valid_filename(PurePosixPath(cahier.chemin).name) or "notebook.ipynb"
    reponse["Content-Disposition"] = f'attachment; filename="{nom}"'
    return reponse


# --- API -------------------------------------------------------------------------

@require_POST
def api_cellule(request):
    """Enregistre ce que le compte a écrit dans une cellule (ou revient au notebook)."""
    data = _json(request)
    if data is None:
        return _erreur("Requête invalide.")
    vault = get_vault()
    cahier, erreur = _cahier(vault, data.get("chemin"))
    if erreur:
        return erreur
    c = cahier.cellule(str(data.get("cellule", "")))
    if c is None or (c["type"] == "markdown" and not cahiers.est_reponse(c["source"])) or c["type"] == "raw":
        return _erreur("Cette cellule n'existe plus ou ne se modifie pas : recharge la page.", 404)
    joueur = request.user.get_username()
    if data.get("reinitialiser"):
        ReponseCellule.objects.filter(player=joueur, cahier=cahier.chemin, cellule=c["id"]).delete()
        return JsonResponse({"cellule": _vue_cellule(vault, cahier, c, None, _rendus(vault, cahier))})
    source = data.get("source")
    limite = cahiers.REPONSE_MAX if c["type"] == "markdown" else atelier.SOURCE_MAX
    if not isinstance(source, str) or len(source) > limite:
        return _erreur(f"Texte invalide ou trop long ({limite} caractères au plus).")
    r, cree = ReponseCellule.objects.get_or_create(player=joueur, cahier=cahier.chemin, cellule=c["id"],
                                                   defaults={"source": source})
    if not cree and r.source != source:
        r.source = source
        r.save(update_fields=["source", "modifie_le"])
    if c["type"] == "markdown":
        return JsonResponse({"html": cahiers.rendre_reponse(vault, cahier.chemin, source)})
    return JsonResponse({"ok": True})


@require_POST
def api_executer(request):
    data = _json(request)
    if data is None:
        return _erreur("Requête invalide.")
    if not atelier.peut_executer(request.user):
        return _erreur("Ton compte ne peut pas exécuter de code.", 403)
    vault = get_vault()
    cahier, erreur = _cahier(vault, data.get("chemin"))
    if erreur:
        return erreur
    c = cahier.cellule(str(data.get("cellule", "")))
    if c is None or c["type"] != "code":
        return _erreur("Cette cellule n'existe plus : recharge la page.", 404)
    if not cahier.executable:
        return _erreur("Ce notebook n'est pas en C++.", 400)
    source = data.get("source")
    if not isinstance(source, str) or len(source) > atelier.SOURCE_MAX:
        return _erreur("Code invalide ou trop long.")
    try:
        ex = atelier.demarrer(request.user, vault, cahier, c["id"], source, libre=bool(data.get("libre")))
    except PermissionError as e:
        return _erreur(str(e), 503)
    return JsonResponse({"id": ex.id})


@require_GET
def api_execution(request, identifiant):
    ex = atelier.trouver(identifiant, request.user)
    if ex is None:
        return _erreur("Exécution inconnue (terminée depuis longtemps ?).", 404)
    try:
        depuis = int(request.GET.get("depuis", 0))
    except ValueError:
        depuis = 0
    fini = ex.fini  # lu avant les événements : rien ne manque quand fini est vrai
    evenements, total = ex.lire(depuis)
    vault = get_vault()
    reponse = {"etat": ex.etat, "attend": ex.attend, "interactif": ex.interactif, "n": total, "fini": fini,
               "evenements": cahiers.pour_affichage(vault, ex.cahier.chemin, evenements)}
    if fini:
        reponse["etats"] = {e: etat for (_, e), etat in
                            atelier.etats(request.user.get_username(), [ex.cahier.chemin]).items()}
    return JsonResponse(reponse)


@require_POST
def api_saisie(request, identifiant):
    ex = atelier.trouver(identifiant, request.user)
    if ex is None:
        return _erreur("Exécution inconnue.", 404)
    data = _json(request)
    if data is None:
        return _erreur("Requête invalide.")
    ligne = data.get("ligne")
    if ligne is not None and not isinstance(ligne, str):
        return _erreur("Saisie invalide.")
    if not ex.saisir(None if ligne is None else ligne.replace("\r", "").replace("\n", " ")[:10_000]):
        if not ex.interactif:
            return _erreur("Ce programme lit les saisies du corrigé (ou de //@ entree), pas le clavier.", 409)
        return _erreur("Le programme ne lit plus ce que tu tapes (ou il est déjà fini).", 429)
    return JsonResponse({"ok": True})


@require_POST
def api_arreter(request, identifiant):
    ex = atelier.trouver(identifiant, request.user)
    if ex is None:
        return _erreur("Exécution inconnue.", 404)
    ex.arreter()
    return JsonResponse({"ok": True})


@require_POST
def api_noter(request):
    """Boutons « ✓ Je l'ai réussi » / « ↻ À revoir » en bas d'un exercice."""
    data = _json(request)
    if data is None:
        return _erreur("Requête invalide.")
    vault = get_vault()
    cahier, erreur = _cahier(vault, data.get("chemin"))
    if erreur:
        return erreur
    exercice = str(data.get("exercice", ""))
    if exercice not in {e for e, _, _ in cahier.exercices()}:
        return _erreur("Exercice inconnu.", 404)
    reussi = bool(data.get("reussi"))
    e = atelier.noter(request.user.get_username(), cahier.chemin, exercice, reussi, forcer=not reussi)
    return JsonResponse({"etat": e.etat})


@never_cache
@require_GET
def fichiers(request, path):
    """Un fichier écrit par un programme du compte (dossier fichiers_crees), téléchargé ;
    sans ``f`` : la liste de ces fichiers (JSON, rafraîchie par la page après une exécution)."""
    vault = get_vault()
    cahier, erreur = _cahier(vault, path)
    if erreur:
        raise Http404("Notebook introuvable")
    relatif = request.GET.get("f")
    if relatif is None:
        base = reverse("wiki:atelier_fichiers", args=[cahier.chemin])
        return JsonResponse({"fichiers": [
            {"nom": nom, "taille": octets, "url": f"{base}?{urlencode({'f': nom})}"}
            for nom, octets in atelier.fichiers_crees(request.user, cahier)]})
    if atelier.en_cours(request.user):
        return HttpResponse("Un de tes programmes tourne encore : réessaie quand il a fini.",
                            status=409, content_type="text/plain; charset=utf-8")
    fichier = atelier.ouvrir_fichier_cree(request.user, cahier, relatif)
    if fichier is None:
        raise Http404("Fichier introuvable")
    reponse = FileResponse(fichier, as_attachment=True, filename=PurePosixPath(relatif).name)
    reponse.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return reponse


@require_POST
def vider(request, path):
    vault = get_vault()
    cahier, erreur = _cahier(vault, path)
    if erreur:
        raise Http404("Notebook introuvable")
    if atelier.en_cours(request.user):
        messages.error(request, "Un de tes programmes tourne encore : vide le dossier quand il a fini.")
    else:
        atelier.vider_fichiers_crees(request.user, cahier)
    etape = request.POST.get("etape", "")
    return redirect(_url_cahier(cahier.chemin, etape if any(e["id"] == etape for e in cahier.etapes) else None))


@require_POST
def importer_progression(request):
    """Reprend un progression.json du tutoriel C++ ({"1.3": {"etat": "réussi", "essais": 2}}) :
    fichier envoyé, sinon celui du dossier choisi dans le coffre."""
    vault = get_vault()
    dossier = str(request.POST.get("dossier", "")).strip("/")
    catalogue = cahiers.catalogue(vault, dossier)
    if not catalogue:
        messages.error(request, "Aucun exercice numéroté dans ce dossier.")
        return redirect("wiki:atelier")
    envoi = request.FILES.get("fichier")
    try:
        if envoi is not None:
            if envoi.size > 2_000_000:
                raise ValueError("fichier trop gros")
            donnees = json.loads(envoi.read().decode("utf-8-sig"))
        else:
            piece = vault.attachments.get(f"{dossier}/progression.json".lstrip("/").lower())
            if piece is None:
                raise ValueError(f"pas de progression.json dans « {dossier or 'la racine'} »")
            donnees = json.loads((vault.root / piece.path).read_text(encoding="utf-8-sig"))
        if not isinstance(donnees, dict):
            raise ValueError("format inattendu")
    except (OSError, ValueError, UnicodeDecodeError) as e:
        messages.error(request, f"Progression illisible : {e}.")
        return redirect("wiki:atelier")
    joueur = request.user.get_username()
    repris = 0
    for numero, valeur in donnees.items():
        if numero not in catalogue or not isinstance(valeur, dict) or valeur.get("etat") not in ETATS:
            continue
        chemin = catalogue[numero][0]
        e, _ = ExerciceAtelier.objects.get_or_create(player=joueur, cahier=chemin, exercice=numero)
        # Une réussite n'est jamais effacée par l'import.
        if e.etat != ExerciceAtelier.REUSSI or valeur["etat"] == ExerciceAtelier.REUSSI:
            e.etat = valeur["etat"]
        essais = valeur.get("essais")
        e.essais = max(e.essais, essais if isinstance(essais, int) and 0 <= essais < 10**6 else 0)
        e.save()
        repris += 1
    messages.success(request, f"{repris} exercice{'s' if repris > 1 else ''} repris dans « {dossier or 'la racine'} ».")
    return redirect("wiki:atelier")
