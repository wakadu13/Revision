"""Atelier C++ : exécution des cellules des notebooks (wiki/cahiers.py) depuis le site.

Le navigateur envoie le code d'une cellule (``demarrer``), puis demande la suite toutes
les fractions de seconde (``Execution.lire``) : la sortie arrive au fur et à mesure.
Les lignes tapées au clavier (std::cin) arrivent par une autre requête
(``Execution.saisir``). Le programme tourne dans un fil du serveur : gunicorn n'a qu'un
processus (config/gunicorn.conf.py), tout reste en mémoire.

Chaque compte a, par dossier de notebooks, un espace de travail gardé entre deux
exécutions (WIKI_CPP_DOSSIER/comptes/<compte>/<dossier>/) : le programme tourne dans
son sous-dossier fichiers_crees/, à côté de liens vers le contenu du dossier du
notebook (images/, en-têtes...), comme dans le tutoriel et les TD.
"""

import base64
import dataclasses
import fcntl
import hashlib
import logging
import os
import queue
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from accounts.roles import is_admin

from . import atelier_moteur as moteur
from . import cahiers
from .models import ExerciceAtelier, ReponseCellule

log = logging.getLogger(__name__)

SOURCE_MAX = 200_000  # caractères d'une cellule
SANS_NOUVELLES = 45  # s sans nouvelles du navigateur : la page est fermée, on arrête
GARDE_FIN = 300  # s pendant lesquelles une exécution finie reste lisible
ATTENTE_PLACE = 180  # s d'attente d'une place libre au plus
EVENEMENTS_MAX = 20_000
TEXTE_MEMOIRE_MAX = 400_000  # caractères de sortie gardés en mémoire pour une exécution
IMAGES_MEMOIRE_MAX = 12_000_000  # caractères (base64) d'images gardés pour une exécution
SAISIES_MAX = 100  # lignes tapées pas encore lues par le programme
ATTENTE_PRECEDENTE = 60  # s d'attente au plus de la fin du programme précédent du compte
LIENS_MAX = 500  # éléments du dossier du notebook visibles depuis l'espace de travail
# Jamais visibles depuis l'espace de travail : les corrigés et la progression du tutoriel.
CACHES = {"corriges.json", "progression.json", "fichiers_crees"}
# Verrous des comptes du bac à sable, communs aux processus du wiki d'un même système
# (même /run ; dans Docker, un même conteneur) : le premier dossier utilisable, à root
# seul. Chemins fixes, qui ne dépendent pas de TMPDIR.
VERROUS = (Path("/run/wiki-atelier"), Path("/dev/shm/wiki-atelier-verrous"), Path("/tmp/wiki-atelier-verrous"))
CEDER = 0.5  # s : une place rendue attend avant de resservir ici quand un autre processus attend son compte


# --- Service : compilateur, bac à sable, places --------------------------------

@dataclasses.dataclass
class Service:
    atelier: moteur.Atelier | None = None
    raison: str = ""  # pourquoi rien ne peut être exécuté (atelier None)
    avertissement: str = ""  # isolement réduit
    dossier: Path | None = None
    uid_base: int | None = None  # comptes sans droits (serveur root)
    verrous: Path | None = None  # dossier des verrous de ces comptes
    bwrap_a_essayer: str | None = None  # bubblewrap à essayer au premier programme (comptes pris au démarrage)
    bwrap_exige: bool = False  # WIKI_CPP_BWRAP=1
    verrou_bwrap: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    places: queue.Queue = dataclasses.field(default_factory=queue.Queue)

    @property
    def disponible(self):
        return self.atelier is not None


_service = None
_verrou_service = threading.Lock()


def service():
    global _service
    with _verrou_service:
        if _service is None:
            try:
                _service = _creer()
            except OSError as e:
                log.exception("Atelier C++ indisponible")
                _service = Service(raison=f"L'atelier C++ n'a pas pu démarrer : {e}")
        return _service


def reinitialiser():
    """Oublie la configuration (tests, changement de réglages)."""
    global _service
    with _verrou_service:
        _service = None
    moteur.trouver_compilateur.cache_clear()


# Un compte du bac à sable ne sert qu'à un programme à la fois dans tout le système, même
# entre deux processus du wiki (un second serveur, des tests lancés à côté) : sinon le
# nettoyage du compte (kill(-1), fichiers temporaires) arrêterait et effacerait le
# programme de l'autre processus.

def dossier_verrous():
    """Dossier des verrous des comptes : à root seul, commun aux processus du système."""
    raisons = []
    for d in VERROUS:
        try:
            d.mkdir(mode=0o700, exist_ok=True)
            s = d.lstat()
            if not stat.S_ISDIR(s.st_mode):
                raisons.append(f"{d} n'est pas un dossier")
            elif s.st_uid != os.geteuid():
                raisons.append(f"{d} appartient au compte {s.st_uid} (à supprimer)")
            else:
                os.chmod(d, 0o700)
                return d
        except OSError as e:
            raisons.append(f"{d} : {e.strerror or e}")
    raise OSError("aucun dossier sûr pour les verrous des comptes du bac à sable (" + " ; ".join(raisons) + ")")


def _ouvrir_verrou(dossier, nom):
    return os.open(dossier / nom, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def prendre_compte(dossier, uid, attente=0.0):
    """Prend le compte ``uid`` pour un programme : descripteur à rendre avec
    ``rendre_compte``, ou None si le compte reste pris (par ce processus ou un autre)
    pendant ``attente`` secondes. Un processus qui meurt rend ses comptes."""
    fd = _ouvrir_verrou(dossier, f"{uid}.verrou")
    fin = time.monotonic() + attente
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= fin:
                os.close(fd)
                return None
            time.sleep(0.1)


def rendre_compte(fd):
    if fd is not None:
        os.close(fd)


# Attentes de ce processus : un fichier <uid>.attente.<pid> par compte attendu, verrouillé
# (partagé) tant qu'un de ses programmes attend ce compte. Un par processus, pour que les
# programmes d'ici qui attendent ne retiennent pas les places rendues ici.
_attentes = {}  # (pid, dossier, uid) -> [descripteur, programmes qui attendent]
_verrou_attentes = threading.Lock()


def attendre_compte(dossier, uid):
    """Signale aux autres processus du wiki qu'un programme d'ici attend le compte ``uid``
    (pris ailleurs). ``fin_attente`` dès qu'il a une place."""
    cle = (os.getpid(), str(dossier), uid)
    with _verrou_attentes:
        a = _attentes.get(cle)
        if a is None:
            fd = _ouvrir_verrou(dossier, f"{uid}.attente.{cle[0]}")
            fcntl.flock(fd, fcntl.LOCK_SH)
            a = _attentes[cle] = [fd, 0]
        a[1] += 1


def fin_attente(dossier, uid):
    cle = (os.getpid(), str(dossier), uid)
    with _verrou_attentes:
        a = _attentes.get(cle)
        if a is None:
            return
        a[1] -= 1
        if a[1] <= 0:
            del _attentes[cle]
            try:
                os.unlink(Path(dossier) / f"{uid}.attente.{cle[0]}")
            except OSError:
                pass
            os.close(a[0])


def quelqu_un_attend(dossier, uid):
    """Un programme d'un autre processus du wiki attend-il le compte ``uid`` ?"""
    prefixe, moi = f"{uid}.attente.", f"{uid}.attente.{os.getpid()}"
    with os.scandir(dossier) as entrees:
        noms = [e.name for e in entrees if e.name.startswith(prefixe) and e.name != moi]
    for nom in noms:
        try:
            fd = os.open(Path(dossier) / nom, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # libre : processus parti (ou plus en attente)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
    return False


def _essayer_bwrap(chemin, verrous, uid_base, attente=2.0):
    """bubblewrap marche-t-il sous un compte du bac à sable ? None : pas essayé, tous les
    comptes restant pris par un autre processus du wiki. L'essai se fait toujours sous un
    compte pris (nettoyé avant) : le nettoyage d'un autre processus ne peut pas le couper."""
    if uid_base is None:
        return moteur.bwrap_fonctionne(chemin)
    fin = time.monotonic() + attente
    while True:
        for uid in range(uid_base, uid_base + max(1, settings.WIKI_CPP_SIMULTANES)):
            verrou = prendre_compte(verrous, uid)
            if verrou is None:
                continue
            try:
                if moteur.nettoyer_compte(uid):
                    return moteur.bwrap_fonctionne(chemin, uid, uid)
            finally:
                rendre_compte(verrou)
        if time.monotonic() >= fin:
            return None
        time.sleep(0.1)


def _essai_differe(s, uid):
    """Essai de bubblewrap remis au premier programme (comptes tous pris au démarrage) :
    sous le compte que ce programme vient de prendre, avant qu'il ne tourne."""
    with s.verrou_bwrap:
        chemin = s.bwrap_a_essayer
        if chemin is None:
            return
        try:
            if moteur.bwrap_fonctionne(chemin, uid, uid):
                s.atelier = dataclasses.replace(s.atelier, bac=dataclasses.replace(s.atelier.bac, bwrap=chemin))
            elif s.bwrap_exige:
                s.avertissement = f"bubblewrap demandé (WIKI_CPP_BWRAP=1) mais inutilisable ici. {s.avertissement}".strip()
        finally:
            # Seulement maintenant : un programme qui arrive pendant l'essai l'attend (verrou),
            # puis part avec l'atelier à jour.
            s.bwrap_a_essayer = None


def traversable_par_tous(chemin):
    """Un compte quelconque peut-il traverser tous les dossiers jusqu'à ``chemin`` ?"""
    for p in [Path(chemin), *Path(chemin).parents]:
        try:
            if not p.stat().st_mode & stat.S_IXOTH:
                return False
        except OSError:
            return False
    return True


def proteger_donnees():
    """Serveur root : les programmes tournent sous d'autres comptes, qui ne doivent lire
    ni la base (mots de passe, sessions), ni la clé secrète, ni la clé des notifications."""
    data = Path(settings.DATA_DIR)
    fichiers = [data / n for n in (".secret_key", "vapid_prive.pem")]
    base = settings.DATABASES.get("default", {})
    if "sqlite" in base.get("ENGINE", ""):
        nom = Path(base["NAME"])
        fichiers += [nom, *(nom.with_name(nom.name + s) for s in ("-wal", "-shm", "-journal"))]
    for f in fichiers:
        try:
            mode = f.lstat().st_mode
            if stat.S_ISREG(mode) and mode & 0o007:
                os.chmod(f, stat.S_IMODE(mode) & ~0o007)
        except OSError:
            continue


def _creer():
    if not settings.WIKI_CPP:
        return Service(raison="L'exécution du C++ est désactivée sur ce serveur (WIKI_CPP=0).")
    compilateur = moteur.trouver_compilateur(settings.WIKI_CPP_COMPILATEUR)
    if compilateur is None:
        return Service(raison="Aucun compilateur C++ (clang++ ou g++) n'est installé sur le serveur : "
                              "voir la documentation, « Atelier C++ ».")
    secours = None
    if compilateur.famille == "clang":
        gpp = moteur.trouver_compilateur("g++")
        secours = gpp if gpp is not None and gpp.famille == "gcc" else None

    dossier = Path(settings.WIKI_CPP_DOSSIER)
    root = os.geteuid() == 0
    uid_base = settings.WIKI_CPP_UID if root else None
    for d in (dossier, dossier / "comptes"):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o711)  # traversable, pas listable
    verrous = dossier_verrous() if root else None
    if root:
        proteger_donnees()
    # L'en-tête précompilé est lu par les comptes du bac à sable.
    pre = dossier / "precompile" if traversable_par_tous(dossier) else \
        Path(tempfile.gettempdir()) / "wiki-atelier-precompile"
    pre.mkdir(parents=True, exist_ok=True)
    os.chmod(pre, 0o755)

    bwrap, avertissement, a_essayer = None, "", None
    choix = settings.WIKI_CPP_BWRAP.strip().lower()
    exige = choix in ("1", "oui", "true", "yes", "on")
    if choix not in ("0", "non", "false", "no", "off"):
        chemin = shutil.which("bwrap")
        essai = _essayer_bwrap(chemin, verrous, uid_base) if chemin and traversable_par_tous(dossier) else False
        if essai is None:
            a_essayer = chemin
        elif essai:
            bwrap = chemin
        elif exige:
            avertissement = "bubblewrap demandé (WIKI_CPP_BWRAP=1) mais inutilisable ici. "
    # Cachés au programme par bubblewrap : données du wiki (base, autres comptes) et projet.
    gardes = [Path(compilateur.chemin).resolve(), *(Path(p).resolve() for p in [os.environ.get("CONDA_PREFIX")] if p)]
    masques = tuple(str(m) for m in dict.fromkeys([Path(settings.DATA_DIR).resolve(), Path(settings.BASE_DIR).resolve()])
                    if not any(g.is_relative_to(m) for g in gardes))
    if uid_base is None and bwrap is None:
        avertissement += ("Isolement réduit : le serveur ne tourne pas en root et bubblewrap est absent, donc les "
                          "programmes tournent sous le compte du wiki. Ne donne l'exécution qu'à des comptes de confiance.")
    bac = moteur.Bac(memoire_programme=settings.WIKI_CPP_MEMOIRE << 20, bwrap=bwrap, masques=masques)
    precompile = moteur.Precompile(pre) if settings.WIKI_CPP_PRECOMPILE else None
    s = Service(atelier=moteur.Atelier(compilateur, bac, precompile, secours), avertissement=avertissement.strip(),
                dossier=dossier, uid_base=uid_base, verrous=verrous, bwrap_a_essayer=a_essayer, bwrap_exige=exige)
    for i in range(max(1, settings.WIKI_CPP_SIMULTANES)):
        s.places.put(i)
    return s


def peut_executer(user):
    """Les admins, les comptes autorisés sur /utilisateurs/, ou tous (WIKI_CPP_POUR_TOUS)."""
    if not user.is_authenticated or not user.is_active:
        return False
    return is_admin(user) or settings.WIKI_CPP_POUR_TOUS or user.has_perm("wiki.executer_cpp")


# --- Espace de travail d'un compte -------------------------------------------

def nom_espace(dossier):
    lisible = re.sub(r"[^\w.-]+", "_", dossier or "racine").strip("._")[-50:] or "dossier"
    return f"{lisible}-{hashlib.sha256(dossier.encode()).hexdigest()[:10]}"


def chemin_espace(user, cahier):
    return Path(settings.WIKI_CPP_DOSSIER) / "comptes" / str(user.pk) / nom_espace(cahier.dossier)


def preparer_espace(user, cahier, vault):
    """Crée ou met à jour l'espace de travail : (espace, dossier courant du programme).

    L'espace reste au serveur (traversable, pas modifiable par les programmes) : seul son
    sous-dossier fichiers_crees est confié au compte du bac à sable pendant une exécution."""
    espace = chemin_espace(user, cahier)
    espace.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(espace.parent, 0o711)
    espace.mkdir(exist_ok=True)
    if espace.is_symlink():
        raise OSError(f"espace de travail inattendu : {espace}")
    os.chown(espace, os.geteuid(), os.getegid(), follow_symlinks=False)
    os.chmod(espace, 0o711)
    cwd = espace / "fichiers_crees"
    # Le programme a pu remplacer fichiers_crees par un lien : on refait un vrai dossier.
    if cwd.is_symlink() or (cwd.exists() and not cwd.is_dir()):
        cwd.unlink()
    cwd.mkdir(exist_ok=True)
    source = (vault.root / cahier.dossier).resolve()
    voulus = {}
    try:
        for e in sorted(source.iterdir())[:LIENS_MAX]:
            if not e.name.startswith(".") and e.name not in CACHES:
                voulus[e.name] = str(e)
    except OSError:
        pass
    for e in espace.iterdir():
        if e.name == "fichiers_crees":
            continue
        if not e.is_symlink():  # laissé par une ancienne version, quand l'espace était au programme
            shutil.rmtree(e, ignore_errors=True) if e.is_dir() else e.unlink(missing_ok=True)
        elif voulus.get(e.name) != os.readlink(e):
            e.unlink()
    for nom, cible in voulus.items():
        lien = espace / nom
        if not lien.is_symlink() and not lien.exists():
            lien.symlink_to(cible)
    return espace, cwd


def _changer_proprietaire(dossier, uid, gid):
    """chown -R sans suivre aucun lien (à faire quand aucun programme ne tourne dedans)."""
    os.chown(dossier, uid, gid, follow_symlinks=False)
    os.chmod(dossier, 0o700)
    for racine, dossiers, fichiers in os.walk(dossier, followlinks=False):
        for nom in dossiers + fichiers:
            try:
                os.chown(os.path.join(racine, nom), uid, gid, follow_symlinks=False)
            except OSError:
                pass


def donner(cwd, uid):
    """Confie le dossier fichiers_crees au compte du bac à sable, le temps d'une exécution."""
    _changer_proprietaire(cwd, uid, uid)


def reprendre(cwd):
    """Après l'exécution : fichiers_crees revient au serveur, inaccessible aux comptes du bac à sable."""
    try:
        _changer_proprietaire(cwd, os.geteuid(), os.getegid())
    except OSError:
        pass


def taille(dossier, limite=None, entrees_max=50_000):
    """Octets des fichiers du dossier (parcours sûr même pendant qu'un programme y écrit :
    aucun lien suivi). Trop de fichiers compte comme un dépassement de ``limite``."""
    total, n = 0, 0
    try:
        for _, dossiers, fichiers, fd in os.fwalk(dossier, follow_symlinks=False):
            n += len(dossiers) + len(fichiers)
            for nom in fichiers:
                try:
                    s = os.stat(nom, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(s.st_mode):
                    total += s.st_size
            if n > entrees_max:
                return max(total, (limite or 0) + 1)
            if limite is not None and total > limite:
                break
    except OSError:
        pass
    return total


def nom_lisible(nom):
    """Vrai si le nom de fichier est de l'UTF-8 valide (un programme peut écrire n'importe quels octets)."""
    try:
        os.fsencode(nom).decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def fichiers_crees(user, cahier):
    """[(chemin relatif, taille)] des fichiers que les programmes du compte ont écrits."""
    cwd = chemin_espace(user, cahier) / "fichiers_crees"
    if cwd.is_symlink() or not cwd.is_dir():
        return []
    trouves = []
    for racine, dossiers, fichiers in os.walk(cwd, followlinks=False):
        dossiers[:] = sorted(d for d in dossiers if nom_lisible(d))
        for nom in sorted(fichiers):
            p = Path(racine, nom)
            if not nom_lisible(nom):
                continue
            try:
                s = p.lstat()
            except OSError:
                continue
            if stat.S_ISREG(s.st_mode):
                trouves.append((p.relative_to(cwd).as_posix(), s.st_size))
            if len(trouves) >= 300:
                return trouves
    return trouves


def ouvrir_fichier_cree(user, cahier, relatif):
    """Fichier (ouvert en lecture) écrit par un programme du compte, ou None.

    Ouvert morceau par morceau depuis fichiers_crees, sans jamais suivre de lien : un
    programme qui tourne encore ne peut pas glisser un lien (ou un lien physique) vers un
    fichier du serveur entre la vérification et la lecture."""
    parties = PurePosixPath(relatif).parts
    if not parties or relatif.startswith("/") or any(x in (".", "..") for x in parties) or not nom_lisible(relatif):
        return None
    cwd = chemin_espace(user, cahier) / "fichiers_crees"
    try:
        dossier = os.open(cwd, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        for x in parties[:-1]:
            suivant = os.open(x, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dossier)
            os.close(dossier)
            dossier = suivant
        fd = os.open(parties[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dossier)
    except OSError:
        return None
    finally:
        os.close(dossier)
    s = os.fstat(fd)
    if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:
        os.close(fd)
        return None
    os.set_blocking(fd, True)
    return os.fdopen(fd, "rb")


def vider_fichiers_crees(user, cahier):
    cwd = chemin_espace(user, cahier) / "fichiers_crees"
    if cwd.is_symlink():
        cwd.unlink()
    elif cwd.is_dir():
        shutil.rmtree(cwd, ignore_errors=True)


# --- Progression ---------------------------------------------------------------

def noter(username, chemin, exercice, reussi, forcer=False):
    """Enregistre un essai. Un échec n'efface une réussite que si ``forcer`` (//@ refaire,
    bouton « À revoir »)."""
    e, _ = ExerciceAtelier.objects.get_or_create(player=username, cahier=chemin, exercice=exercice)
    e.essais += not forcer
    if reussi:
        e.etat = ExerciceAtelier.REUSSI
    elif forcer:
        e.etat = ExerciceAtelier.REVOIR
    e.save()
    return e


def etats(username, chemins):
    """{(cahier, exercice): état} pour ces notebooks."""
    return {(e.cahier, e.exercice): e.etat
            for e in ExerciceAtelier.objects.filter(player=username, cahier__in=list(chemins))}


def bilan_dossier(vault, username, cahier):
    """« **3/10** exercices réussis » pour le notebook (ou tout son dossier, pour le tutoriel)."""
    if cahier.numerote:
        liste = [(c, n) for n, (c, _, _) in cahiers.catalogue(vault, cahier.dossier).items()]
        nom = cahier.dossier or "ce dossier"
    else:
        liste = [(cahier.chemin, n) for n, _, _ in cahier.exercices()]
        nom = cahier.titre
    if not liste:
        return ""
    connus = etats(username, {c for c, _ in liste})
    reussis = sum(connus.get(x) == ExerciceAtelier.REUSSI for x in liste)
    revoir = sum(connus.get(x) == ExerciceAtelier.REVOIR for x in liste)
    suite = f", {revoir} à revoir" if revoir else ""
    return f"{nom} : **{reussis}/{len(liste)}** exercices réussis{suite} · [progression](/atelier/)"


# --- Exécutions ----------------------------------------------------------------

class Execution:
    """Un programme lancé depuis une page : file d'événements lue par le navigateur."""

    def __init__(self, user, cahier, cellule, source, libre):
        self.id = secrets.token_urlsafe(18)
        self.user_pk, self.username = user.pk, user.get_username()
        self.cahier, self.cellule, self.source, self.libre = cahier, cellule, source, libre
        self.etat = "attente"  # attente, compilation, execution, fini
        self.evenements = []
        self.attend = False  # le programme attend une saisie
        self.saisies = queue.Queue()
        self.arret = threading.Event()
        self.vu = time.monotonic()
        self.fini_le = None
        self.debut = time.monotonic()
        self.debut_date = timezone.now()
        self.place = None
        self.verrou = None  # compte du bac à sable de la place, réservé aux autres processus
        self.interactif = True  # faux : le programme lit les saisies du corrigé ou de //@ entree
        self.termine = threading.Event()  # tout est fini, place rendue
        self.precedentes = []  # exécutions du compte arrêtées pour lancer celle-ci
        self._verrou = threading.Lock()
        self._caracteres = 0
        self._images = 0
        self._coupe = set()

    def ajouter(self, e):
        """Ajoute un événement, dans les limites de mémoire (texte, images) d'une exécution."""
        with self._verrou:
            if len(self.evenements) >= EVENEMENTS_MAX:
                return
            if e["t"] == "image":
                taille, limite, compteur = len(e.get("data", "")), IMAGES_MEMOIRE_MAX, "_images"
                note = "(D'autres images ne sont pas affichées : trop lourdes en tout.)\n"
            elif e["t"] in ("stdout", "stderr", "stdin"):
                taille, limite, compteur = len(e.get("x", "")), TEXTE_MEMOIRE_MAX, "_caracteres"
                note = "\n… (suite de la sortie coupée)\n"
            else:  # cartes et erreurs, écrites par le serveur (messages du compilateur au plus)
                if len(e.get("x", "")) > moteur.SORTIE_MAX:
                    e = {**e, "x": e["x"][:moteur.SORTIE_MAX] + "\n…"}
                self.evenements.append(e)
                return
            deja = getattr(self, compteur)
            if deja + taille > limite:
                if compteur == "_caracteres" and deja < limite:  # le début du morceau tient encore
                    self.evenements.append({**e, "x": e["x"][:limite - deja]})
                    setattr(self, compteur, limite)
                if compteur not in self._coupe:
                    self._coupe.add(compteur)
                    self.evenements.append({"t": "stderr", "x": note})
                return
            setattr(self, compteur, deja + taille)
            self.evenements.append(e)

    def ecrire(self, flux, texte):
        self.ajouter({"t": flux, "x": texte})

    def carte(self, markdown):
        self.ajouter({"t": "carte", "md": markdown})

    def erreur(self, titre, detail=""):
        self.ajouter({"t": "erreur", "titre": titre, "x": detail})

    def lire(self, depuis):
        """(événements depuis le numéro ``depuis``, total) ; compte comme un signe de vie."""
        self.vu = time.monotonic()
        with self._verrou:
            depuis = max(0, min(depuis, len(self.evenements)))
            return self.evenements[depuis:], len(self.evenements)

    def saisir(self, ligne):
        """Ligne tapée (None : fin de saisie). Faux si elle ne peut pas être prise."""
        self.vu = time.monotonic()
        if self.etat not in ("attente", "compilation", "execution") or not self.interactif:
            return False
        if self.saisies.qsize() >= SAISIES_MAX:
            return False
        self.saisies.put(ligne)
        return True

    def arreter(self):
        self.arret.set()

    @property
    def fini(self):
        return self.etat == "fini"


_executions = {}
_verrou_executions = threading.Lock()
_surveillant = None


def trouver(identifiant, user):
    with _verrou_executions:
        ex = _executions.get(identifiant)
    return ex if ex is not None and ex.user_pk == user.pk else None


def en_cours(user):
    """Un programme du compte tourne-t-il (ou attend-il une place) ?"""
    with _verrou_executions:
        return any(ex.user_pk == user.pk and not ex.termine.is_set() for ex in _executions.values())


def _surveiller():
    """Arrête les programmes dont la page est fermée ; oublie les exécutions finies."""
    while True:
        time.sleep(5)
        maintenant = time.monotonic()
        with _verrou_executions:
            for cle, ex in list(_executions.items()):
                if ex.fini and maintenant - ex.fini_le > GARDE_FIN:
                    del _executions[cle]
                elif not ex.fini and maintenant - ex.vu > SANS_NOUVELLES:
                    ex.arreter()


def demarrer(user, vault, cahier, cellule, source, libre=False):
    """Lance l'exécution d'une cellule (``libre`` : sans la vérification du corrigé)."""
    global _surveillant
    s = service()
    if not s.disponible:
        raise PermissionError(s.raison)
    ex = Execution(user, cahier, cellule, source[:SOURCE_MAX], libre)
    with _verrou_executions:
        # Un seul programme par compte : le précédent (autre onglet...) est arrêté, et le
        # nouveau attend qu'il ait fini (même espace de travail) ; les exécutions finies
        # du compte sont oubliées (mémoire).
        for cle, autre in list(_executions.items()):
            if autre.user_pk != user.pk:
                continue
            if autre.termine.is_set():
                del _executions[cle]
            else:
                autre.arreter()
                ex.precedentes.append(autre)
        _executions[ex.id] = ex
        if _surveillant is None or not _surveillant.is_alive():
            _surveillant = threading.Thread(target=_surveiller, daemon=True, name="atelier-surveillance")
            _surveillant.start()
    threading.Thread(target=_executer, args=(s, ex, user, vault), daemon=True, name="atelier-execution").start()
    return ex


def _executer(s, ex, user, vault):
    try:
        _deroulement(s, ex, user, vault)
    except moteur.ErreurCellule as e:
        ex.erreur("Directive", str(e))
    except Exception:  # le fil ne doit jamais mourir sans le dire à la page
        log.exception("Atelier C++ : erreur pendant l'exécution")
        ex.erreur("Erreur du serveur", "L'exécution a échoué de façon inattendue.")
    finally:
        try:
            _garder(ex)
        except Exception:
            log.exception("Atelier C++ : sortie non enregistrée")
        _rendre_place(s, ex)
        ex.fini_le = time.monotonic()
        ex.etat = "fini"
        ex.termine.set()
        connection.close()


def _rendre_place(s, ex):
    """Rend la place, seulement si plus rien ne tourne sous son compte : sinon un reste du
    programme (processus détaché) verrait l'espace du compte qui reprendrait la place."""
    place, ex.place = ex.place, None
    verrou, ex.verrou = ex.verrou, None
    if place is None:
        return
    if s.uid_base is None:
        s.places.put(place)
        return
    uid = s.uid_base + place
    if moteur.nettoyer_compte(uid):
        moteur.nettoyer_temporaires(uid)
        _rendre(s, place, uid, verrou)
        return
    log.error("Atelier C++ : des processus du compte %s survivent ; place %s mise de côté", uid, place)

    def plus_tard():
        for _ in range(360):
            time.sleep(10)
            if moteur.nettoyer_compte(uid):
                moteur.nettoyer_temporaires(uid)
                _rendre(s, place, uid, verrou)
                log.warning("Atelier C++ : place %s rendue", place)
                return
        log.error("Atelier C++ : place %s perdue jusqu'au redémarrage du serveur", place)

    threading.Thread(target=plus_tard, daemon=True, name="atelier-place").start()


def _rendre(s, place, uid, verrou):
    """Rend le compte, puis la place. Si un programme d'un autre processus du wiki attend ce
    compte, la place ne resert ici qu'après un instant : il a le temps de le prendre."""
    rendre_compte(verrou)
    try:
        attend = quelqu_un_attend(s.verrous, uid)
    except OSError:
        attend = False
    if attend:
        t = threading.Timer(CEDER, s.places.put, args=(place,))
        t.daemon = True
        t.start()
    else:
        s.places.put(place)


def _garder(ex):
    """Garde le code et la sortie de la cellule pour ce compte.

    Si l'élève a modifié (et enregistré) la cellule pendant que le programme tournait, son
    nouveau code est gardé : seule la sortie est mise à jour."""
    if ex.cahier.cellule(ex.cellule) is None:
        return
    sorties = cahiers.limiter(ex.evenements)
    cle = {"player": ex.username, "cahier": ex.cahier.chemin, "cellule": ex.cellule}
    for _ in range(2):
        with transaction.atomic():
            r = ReponseCellule.objects.select_for_update().filter(**cle).first()
            if r is None:
                try:
                    with transaction.atomic():
                        ReponseCellule.objects.create(**cle, source=ex.source, sorties=sorties)
                    return
                except IntegrityError:  # enregistrée entre-temps par la page : on recommence
                    continue
            if r.source != ex.source and r.modifie_le > ex.debut_date:
                ReponseCellule.objects.filter(pk=r.pk).update(sorties=sorties)
            else:
                r.source, r.sorties = ex.source, sorties
                r.save(update_fields=["source", "sorties", "modifie_le"])
            return


def _attendre_precedentes(ex):
    """Le programme précédent du compte (arrêté par demarrer) doit avoir rendu l'espace de travail."""
    limite = time.monotonic() + ATTENTE_PRECEDENTE
    for autre in ex.precedentes:
        while not autre.termine.wait(0.2):
            if ex.arret.is_set():
                return False
            if time.monotonic() > limite:
                ex.erreur("Programme précédent", "Ton programme précédent ne s'arrête pas : réessaie dans un instant.")
                return False
    ex.precedentes = []
    return True


def _prendre_place(s, ex):
    """Attend une place libre (WIKI_CPP_SIMULTANES programmes à la fois) dont le compte du
    bac à sable n'est pas pris par un autre processus du wiki. Faux : arrêt ou trop d'attente."""
    limite = time.monotonic() + ATTENTE_PLACE
    attentes = set()  # comptes pris ailleurs que ce programme attend (vus par quelqu_un_attend)
    try:
        while ex.place is None:
            if ex.arret.is_set():
                ex.erreur("Arrêt", "Programme arrêté à ta demande.")
                return False
            if time.monotonic() > limite:
                ex.erreur("Serveur occupé", "D'autres programmes tournent : réessaie dans un instant.")
                return False
            try:
                place = s.places.get(timeout=0.5)
            except queue.Empty:
                continue
            if s.uid_base is not None:
                uid = s.uid_base + place
                try:
                    ex.verrou = prendre_compte(s.verrous, uid)
                    if ex.verrou is None and uid not in attentes:
                        attendre_compte(s.verrous, uid)
                        attentes.add(uid)
                except OSError:
                    s.places.put(place)
                    raise
                if ex.verrou is None:  # compte pris par un autre processus du wiki : une autre place
                    s.places.put(place)
                    ex.arret.wait(0.1)
                    continue
            ex.place = place
        return True
    finally:
        for uid in attentes:
            fin_attente(s.verrous, uid)


def _deroulement(s, ex, user, vault):
    cellule = moteur.analyser(ex.source, temps_max=settings.WIKI_CPP_TEMPS_MAX)
    if ex.libre:
        cellule.verifier = ""
    ex.interactif = not cellule.verifier and not cellule.entree
    if not _attendre_precedentes(ex):
        if ex.arret.is_set():
            ex.erreur("Arrêt", "Programme arrêté à ta demande.")
        return
    if cellule.notes or cellule.progression:
        _progression(ex, vault, cellule)
        if not moteur.sans_commentaires("".join(cellule.fichiers.values())).strip():
            return
    if not cellule.fichiers:
        return
    if cellule.fenetre:
        ex.ecrire("stdout", "🪟 Pas de fenêtre sur le site : le programme tourne hors écran, "
                            "la capture de la fenêtre s'affiche ici.\n")

    if not _prendre_place(s, ex):
        return

    ex.etat = "compilation"
    uid = s.uid_base + ex.place if s.uid_base is not None else None
    if uid is not None and not moteur.nettoyer_compte(uid):
        ex.erreur("Serveur occupé", "Réessaie dans un instant.")
        return
    if uid is not None and s.bwrap_a_essayer:
        _essai_differe(s, uid)
    atelier = dataclasses.replace(s.atelier, bac=dataclasses.replace(s.atelier.bac, uid=uid, gid=uid, arret=ex.arret))
    espace, cwd = preparer_espace(user, ex.cahier, vault)
    quota = settings.WIKI_CPP_QUOTA << 20
    occupe = taille(cwd, quota)
    if occupe > quota:
        ex.erreur("Dossier plein", f"Les fichiers créés par tes programmes dépassent {settings.WIKI_CPP_QUOTA} Mo : "
                                   "vide le dossier fichiers_crees (en bas de la page).")
        return
    construction = Path(tempfile.mkdtemp(prefix="wiki-atelier-"))
    try:
        if uid is not None:
            donner(cwd, uid)
            os.chown(construction, uid, uid)
        os.chmod(construction, 0o700)
        _compiler_executer(ex, vault, atelier, cellule, construction, espace, cwd, (quota, quota - occupe))
    finally:
        if uid is not None:
            moteur.nettoyer_compte(uid)
            reprendre(cwd)
        shutil.rmtree(construction, ignore_errors=True)


def _compiler_executer(ex, vault, atelier, cellule, construction, espace, cwd, quota):
    inclure = (vault.root / ex.cahier.dossier).resolve()
    if atelier.bac.uid is not None and not atelier.bac.bwrap and not traversable_par_tous(inclure):
        ex.ecrire("stderr", "⚠ Le dossier du notebook n'est pas lisible par les autres comptes du serveur : le programme "
                            "ne verra ni ses en-têtes ni ses images (droits du dossier du coffre à ouvrir en lecture).\n")
    ok, messages, executable = moteur.construire(atelier, cellule, construction, inclure=inclure)
    if ex.arret.is_set():
        ex.erreur("Arrêt", "Programme arrêté à ta demande.")
        return
    if messages:
        ex.ecrire("stderr", messages)
    if not ok:
        _noter_verification(ex, vault, cellule, False)
        aide = moteur.indice_compilation(messages)
        ex.erreur("Compilation impossible.", ("💡 " + aide) if aide else "Commence par la première erreur.")
        return
    if not executable:
        ex.ecrire("stdout", "✔ Compile. Pas de main() : rien à exécuter.\n")
        return

    ex.etat = "execution"
    images = moteur.images_du_dossier(cwd)
    limite, reste = quota
    commun = {"temps": cellule.temps, "memoire": cellule.memoire, "sur_sortie": ex.ecrire, "arret": ex.arret,
              "arguments": cellule.arguments, "qt": "qt" in cellule.bibliotheques, "lecture": [inclure, espace],
              "quota": lambda: taille(cwd, limite) > limite, "fichier_max": reste}
    try:
        if cellule.verifier:
            _verifier(ex, vault, atelier, cellule, construction, cwd, commun)
        else:
            entree = "\n".join(cellule.entree) + "\n" if cellule.entree else None

            def sur_attente(attend):
                ex.attend = attend

            fin = moteur.executer(atelier, construction, cwd, entree=entree, saisies=ex.saisies,
                                  sur_attente=sur_attente, **commun)
            _message_fin(ex, fin, cellule)
    finally:
        ex.attend = False
        if atelier.bac.uid is not None:
            moteur.nettoyer_compte(atelier.bac.uid)  # avant de lire les images
        _images(ex, cwd, images)


def _message_fin(ex, fin, cellule):
    message = moteur.message_fin(fin.code, fin.raison, cellule.temps, cellule.memoire)
    if fin.raison == "arret":
        ex.erreur("Arrêt", message)
        return False
    if fin.raison or fin.code < 0:
        ex.erreur("Arrêt anormal.", message)
        return False
    if message:
        ex.ecrire("stderr", f"\n{message}\n")
    return True


def _images(ex, cwd, avant):
    """Images écrites par le programme (cv::imwrite, capture Qt...) : affichées sous la cellule."""
    nouvelles = moteur.images_nouvelles(cwd, avant)
    for f in nouvelles[:moteur.IMAGES_MAX]:
        nom = os.fsencode(f.name).decode("utf-8", "replace")
        try:
            fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as fichier:
                s = os.fstat(fichier.fileno())
                if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1:  # lien physique vers un autre fichier
                    continue
                if s.st_size > moteur.IMAGE_OCTETS_MAX:
                    ex.ecrire("stderr", f"{nom} : image trop lourde pour être affichée ici.\n")
                    continue
                donnees = fichier.read()
        except OSError:
            continue
        mime = "image/png" if f.suffix.lower() == ".png" else "image/jpeg"
        ex.ajouter({"t": "image", "mime": mime, "data": base64.b64encode(donnees).decode("ascii"), "nom": nom})
    if len(nouvelles) > moteur.IMAGES_MAX:
        ex.ecrire("stdout", f"({len(nouvelles) - moteur.IMAGES_MAX} autres images dans fichiers_crees/)\n")


def _verifier(ex, vault, atelier, cellule, construction, cwd, commun):
    """Exécute le programme avec les saisies de test du corrigé et compare les sorties."""
    trouve = cahiers.trouver_exercice(vault, ex.cahier, cellule.verifier)
    autre = cahiers.charger(vault, trouve[0]) if trouve else None
    corriges = cahiers.corriges(vault, autre or ex.cahier)
    corrige = corriges.get(cellule.verifier)
    essais = corrige["essais"] if corrige else [{"entree": None, "sortie": None}]
    verdicts = []
    for essai in essais:
        if ex.arret.is_set():
            return  # arrêté : ni verdict ni note
        if essai["entree"]:
            ex.ecrire("stdout", "⌨  Saisie de test : " + " ⏎ ".join(essai["entree"].strip().split("\n")) + "\n")
        fin = moteur.executer(atelier, construction, cwd, entree=essai["entree"] or "", **commun)
        if not fin.sortie.endswith("\n"):
            ex.ecrire("stdout", "\n")
        if not _message_fin(ex, fin, cellule):
            if fin.raison != "arret" and not ex.arret.is_set():
                _noter_verification(ex, vault, cellule, False)
            return
        if essai["sortie"] is None:
            continue
        verdict = moteur.comparer(fin.sortie, essai["sortie"]) if corrige["stable"] else "variable"
        verdicts.append(verdict)
        if verdict != "identique":
            titre = {"valeurs": "Sortie du corrigé", "proche": "Sortie du corrigé", "different": "Sortie attendue",
                     "variable": "Exemple de sortie du corrigé"}[verdict]
            ex.carte(f"**{titre} :**\n\n```text\n{essai['sortie'].strip()}\n```")
    if ex.arret.is_set():
        return
    numero = cellule.verifier
    if not corrige:
        ex.carte(f"ℹ️ Pas de vérification automatique pour l'exercice {numero}.")
    elif "different" in verdicts:
        ex.carte("❌ **Le résultat ne correspond pas.** Compare avec la sortie attendue "
                 "(seul le texte diffère ? alors c'est bon : clique « ✓ Je l'ai réussi » en bas de l'étape).")
        _noter_verification(ex, vault, cellule, False)
    elif "proche" in verdicts:
        ex.carte("🔎 **À comparer** : les valeurs attendues y sont, mais avec des nombres en plus ou en moins "
                 "(une boucle qui fait un tour de trop ou de moins ? des nombres dans tes messages ?). "
                 "Compare avec la sortie du corrigé, puis note ton résultat avec les boutons en bas de l'étape.")
    elif "variable" in verdicts:
        ex.carte("🎲 **Résultat variable** d'une exécution à l'autre : compare toi-même avec l'exemple, "
                 "puis note ton résultat avec les boutons en bas de l'étape.")
    elif "valeurs" in verdicts:
        ex.carte("✅ **Les bonnes valeurs y sont** ; seul le texte diffère du corrigé.")
        _noter_verification(ex, vault, cellule, True)
    elif verdicts:
        ex.carte(f"✅ **Exercice {numero} réussi !**")
        _noter_verification(ex, vault, cellule, True)


def _noter_verification(ex, vault, cellule, reussi):
    """Résultat d'une vérification, sans jamais gêner la cellule."""
    numero = cellule.verifier
    if not numero or (not reussi and cahiers.SQUELETTE in ex.source):  # squelette pas encore rempli
        return
    trouve = cahiers.trouver_exercice(vault, ex.cahier, numero)
    if trouve is None:
        return
    noter(ex.username, trouve[0], trouve[1], reussi)
    bilan = bilan_dossier(vault, ex.username, ex.cahier)
    if bilan:
        ex.carte(bilan)


def _progression(ex, vault, cellule):
    """//@ fait, //@ refaire, //@ bilan et //@ progression."""
    cibles = []
    for mot, numero in cellule.notes:
        trouve = cahiers.trouver_exercice(vault, ex.cahier, numero)
        if trouve is None:
            raise moteur.ErreurCellule(f"Exercice inconnu : {numero}")
        cibles.append((mot, trouve))
    for mot, (chemin, numero) in cibles:
        if mot == "bilan":
            ex.carte(f"Exercice {numero} : note ton résultat avec les boutons « ✓ Je l'ai réussi » "
                     "ou « ↻ À revoir » en bas de l'étape.")
            continue
        noter(ex.username, chemin, numero, mot == "fait", forcer=mot == "refaire")
        etat = "✅ noté **réussi**" if mot == "fait" else "🔁 noté **à revoir**"
        ex.carte(f"Exercice {numero} {etat}. {bilan_dossier(vault, ex.username, ex.cahier)}")
    if cellule.progression:
        ex.carte(bilan_dossier(vault, ex.username, ex.cahier) or "Aucun exercice dans ce notebook.")
