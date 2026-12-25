"""Moteur de l'atelier C++ : compile et exécute une cellule de notebook.

Chaque cellule est un vrai programme, compilé par clang++ (ou g++) puis exécuté,
comme dans un terminal. Repris du noyau Jupyter « C++20 (programmes) » du
tutoriel C++, adapté à un serveur :

- le compilateur et le programme tournent dans un « bac à sable » (``Bac``) :
  compte sans droits quand le wiki tourne en root (comme souvent sous Docker),
  limites de calcul, de mémoire, de fichiers et de processus, environnement vidé
  (aucun secret du serveur) et, si bubblewrap fonctionne sur la machine, une vue
  réduite des fichiers et pas de réseau ;
- la saisie au clavier (``std::cin``) arrive par une file : le navigateur envoie
  les lignes au fur et à mesure (voir wiki/atelier_execution.py) ;
- les fragments sans ``main()`` profitent d'un en-tête précompilé de la
  bibliothèque standard (``Precompile``) : 3 à 4 fois plus rapide.

Ce module ne dépend pas de Django.

Lignes spéciales, à placer en tête de cellule (des commentaires pour le C++) :
    //@ entree 7 2         texte envoyé à std::cin (répétable : une ligne chacune)
    //@ options -O2        options de compilation supplémentaires
    //@ arguments a b      arguments de la ligne de commande (argv)
    //@ memoire            active AddressSanitizer et UBSan
    //@ temps 60           limite de temps de calcul en secondes (10 par défaut)
    //@ verifier 1.3       compare la sortie avec celle du corrigé de l'exercice
    //@ fichier io.hpp     la suite de la cellule va dans ce fichier
    //@ bibliotheque qt    ajoute une bibliothèque : opencv, sqlite ou qt (plusieurs possibles)
    //@ fait 1.3 / refaire 1.3 / bilan 1.3 / progression : suivi des exercices
"""

import hashlib
import os
import platform
import queue
import re
import resource
import selectors
import shutil
import signal
import stat
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path

OPTIONS = ["-std=c++20", "-g", "-O0", "-Wall", "-Wextra", "-Wpedantic", "-Wshadow",
           "-Wconversion", "-Wsign-conversion", "-fdiagnostics-color=never"]
MEMOIRE = ["-fsanitize=address,undefined", "-fno-omit-frame-pointer"]
SORTIE_MAX = 100_000  # octets : arrête les boucles infinies qui affichent
ECHO_MAX = 100_000  # caractères de saisie répétés dans la sortie (au-delà, envoyés sans écho)
ENTREE_EN_ATTENTE = 65_536  # octets pas encore lus par le programme : au-delà, les saisies attendent
IMAGES = (".png", ".jpg", ".jpeg")
IMAGES_MAX, IMAGE_OCTETS_MAX = 8, 8_000_000
TEMPS_DEFAUT = 10

# Bibliothèques (//@ bibliotheque ...) : paquets pkg-config (le premier trouvé), sinon
# dossiers d'en-têtes d'un environnement conda (pixi) et bibliothèques à lier.
BIBLIOTHEQUES = {
    "opencv": {"pkg": [["opencv5", "opencv4", "opencv"]], "entetes": [["opencv5", "opencv4"]],
               "lier": ["opencv_core", "opencv_imgproc", "opencv_imgcodecs"]},
    "sqlite": {"pkg": [["sqlite3"]], "lier": ["sqlite3"]},
    "qt": {"pkg": [["Qt6Widgets"], ["Qt6Sql"]],
           "entetes": [["qt6"], ["qt6/QtCore"], ["qt6/QtGui"], ["qt6/QtWidgets"], ["qt6/QtSql"]],
           "options": ["-fPIC"], "lier": ["Qt6Widgets", "Qt6Gui", "Qt6Sql", "Qt6Core"]},
}
SYNONYMES = {"opencv4": "opencv", "opencv5": "opencv", "cv": "opencv", "sqlite3": "sqlite",
             "qt6": "qt", "qtwidgets": "qt", "qtsql": "qt"}

ENTETES = """algorithm array bitset cassert cctype chrono cmath compare concepts cstddef
cstdint cstdlib exception filesystem format fstream functional iomanip iostream iterator
limits map memory numbers numeric optional random ranges set span sstream stdexcept string
string_view tuple type_traits unordered_map utility variant vector""".split()

# Options refusées dans //@ options : elles casseraient la compilation (sortie ailleurs,
# autre langage) ou chargeraient du code dans le compilateur.
OPTIONS_REFUSEES = re.compile(r"^(-o|-x|-B.*|-fplugin.*|-specs.*|--?sysroot.*|-wrapper|-save-temps.*|-fdump.*|@.*)$")


class ErreurCellule(Exception):
    """Directive mal écrite."""


@dataclass
class Cellule:
    fichiers: dict = field(default_factory=dict)
    entree: list = field(default_factory=list)
    options: list = field(default_factory=list)
    arguments: list = field(default_factory=list)
    memoire: bool = False
    temps: int = TEMPS_DEFAUT
    verifier: str = ""
    notes: list = field(default_factory=list)  # (fait | refaire | bilan, numéro)
    bibliotheques: list = field(default_factory=list)
    fenetre: bool = False
    progression: bool = False


def analyser(code, temps_max=60):
    """Sépare les directives //@ du code ; garde les numéros de ligne."""
    c = Cellule()
    nom, lignes = "cellule.cpp", []

    def ranger():
        texte = "\n".join(lignes) + "\n"
        if texte.strip() or nom != "cellule.cpp":
            c.fichiers[nom] = texte

    for ligne in code.replace("\r\n", "\n").split("\n"):
        m = re.match(r"\s*//@\s*(\S+)\s?(.*)$", ligne)
        if not m:
            lignes.append(ligne)
            continue
        mot, reste = sans_accents(m[1].lower()), m[2].rstrip()
        if mot == "fichier":
            ranger()
            nom, lignes = reste.strip(), []
            if (not re.fullmatch(r"[\w.-]+(/[\w.-]+)*", nom) or ".." in nom or nom.startswith("-")
                    or nom in ("programme", "fichiers_crees")):
                raise ErreurCellule(f"Nom de fichier invalide : « {nom} »")
            if nom in c.fichiers:
                raise ErreurCellule(f"Le fichier « {nom} » est déclaré deux fois.")
            continue
        lignes.append("")
        if mot == "entree":
            c.entree.append(reste)
        elif mot == "options":
            for option in reste.split():
                if not option.startswith("-") or OPTIONS_REFUSEES.match(option):
                    raise ErreurCellule(f"Option refusée : « {option} »")
                c.options.append(option)
        elif mot == "arguments":
            c.arguments += reste.split()
        elif mot == "memoire":
            c.memoire = True
        elif mot == "temps":
            if not reste.strip().isdigit():
                raise ErreurCellule("Écris par exemple : //@ temps 60")
            c.temps = max(1, min(int(reste), temps_max))
        elif mot == "verifier":
            c.verifier = reste.strip()
        elif mot in ("fait", "refaire", "bilan"):
            numeros = reste.upper().split()
            if not numeros or (mot == "bilan" and len(numeros) > 1):
                raise ErreurCellule(f"Écris par exemple : //@ {mot} 1.3")
            c.notes += [(mot, n) for n in numeros]
        elif mot == "progression":
            c.progression = True
        elif mot in ("bibliotheque", "bibliotheques"):
            for b in sans_accents(reste.lower()).replace(",", " ").split():
                b = SYNONYMES.get(b, b)
                if b not in BIBLIOTHEQUES:
                    raise ErreurCellule(f"Bibliothèque inconnue : « {b} ». Disponibles : {', '.join(BIBLIOTHEQUES)}")
                if b not in c.bibliotheques:
                    c.bibliotheques.append(b)
            if not c.bibliotheques:
                raise ErreurCellule("Écris par exemple : //@ bibliotheque opencv")
        elif mot == "fenetre":
            c.fenetre = True
        else:
            raise ErreurCellule(f"Directive inconnue : //@ {mot}\nConnues : entree, options, arguments, "
                                "memoire, temps, verifier, fichier, bibliotheque, fenetre, fait, refaire, "
                                "bilan, progression")
    ranger()
    return c


def sans_accents(texte):
    return "".join(c for c in unicodedata.normalize("NFD", texte) if not unicodedata.combining(c))


def sans_commentaires(code):
    motif = r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\\n])*"'
    return re.sub(motif, lambda m: m[0] if m[0][0] == '"' else " ", code, flags=re.S)


def a_un_main(code):
    return re.search(r"\b(int|auto)\s+main\s*\(", sans_commentaires(code)) is not None


# --- Compilateur ---------------------------------------------------------------

@dataclass(frozen=True)
class Compilateur:
    chemin: str
    famille: str  # "clang" ou "gcc"
    version: str


@lru_cache(maxsize=8)
def trouver_compilateur(prefere=""):
    """Le compilateur C++ du serveur : celui demandé (WIKI_CPP_COMPILATEUR), sinon
    clang++, sinon g++. None s'il n'y en a pas."""
    candidats = [prefere] if prefere else ["x86_64-conda-linux-gnu-clang++", "aarch64-conda-linux-gnu-clang++",
                                           "clang++", "g++", "c++"]
    for nom in candidats:
        chemin = shutil.which(nom)
        if not chemin:
            continue
        try:
            r = subprocess.run([chemin, "--version"], capture_output=True, text=True, timeout=20,
                               stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode != 0:
            continue
        version = (r.stdout.strip().splitlines() or [""])[0]
        return Compilateur(chemin, "clang" if "clang" in version.lower() else "gcc", version)
    return None


def pkg_config(*args):
    if not shutil.which("pkg-config"):
        return None
    try:
        r = subprocess.run(["pkg-config", *args], capture_output=True, text=True, timeout=20,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.split() if r.returncode == 0 else None


def prefixe():
    """Dossier d'un environnement conda (pixi) qui contient include/ et lib/, s'il y en a un."""
    racine = os.environ.get("CONDA_PREFIX")
    return Path(racine) if racine else None


@lru_cache(maxsize=32)
def options_bibliotheques(noms):
    """Options de compilation et d'édition de liens pour //@ bibliotheque (tuple de noms)."""
    avant, apres = [], []
    for nom in noms:
        b = BIBLIOTHEQUES[nom]
        trouve = True
        for paquets in b.get("pkg", []):
            drapeaux = next((f for p in paquets if (f := pkg_config("--cflags", "--libs", p)) is not None), None)
            if drapeaux is None:
                trouve = False
                break
            # En-têtes de la bibliothèque en « système » : leurs avertissements ne concernent pas l'élève.
            avant += [("-isystem" + d[2:]) if d.startswith("-I") and len(d) > 2 else d
                      for d in drapeaux if not d.startswith(("-l", "-L", "-Wl"))]
            apres += [d for d in drapeaux if d.startswith(("-l", "-L", "-Wl"))]
        if trouve:
            avant += b.get("options", [])
            continue
        racine = prefixe()
        if racine is not None and (racine / "include").is_dir():
            avant.append(f"-isystem{racine / 'include'}")
            for candidats in b.get("entetes", []):
                dossier = next((racine / "include" / c for c in candidats if (racine / "include" / c).is_dir()), None)
                if dossier is None:
                    raise ErreurCellule(f"La bibliothèque « {nom} » n'est pas installée sur le serveur.")
                avant.append(f"-isystem{dossier}")
            apres += [f"-L{racine / 'lib'}", f"-Wl,-rpath,{racine / 'lib'}"]
        elif nom != "sqlite" or not Path("/usr/include/sqlite3.h").exists():
            raise ErreurCellule(f"La bibliothèque « {nom} » n'est pas installée sur le serveur "
                                "(voir la documentation de l'atelier C++).")
        avant += b.get("options", [])
        apres += [f"-l{l}" for l in b["lier"]]
    # Sans doublons, dans l'ordre.
    return list(dict.fromkeys(avant)), list(dict.fromkeys(apres))


def trouver_moc():
    candidats = []
    for variable in ("libexecdir", "host_bins", "bindir"):
        d = pkg_config(f"--variable={variable}", "Qt6Core")
        if d:
            candidats.append(Path(d[0]) / "moc")
    racine = prefixe()
    if racine is not None:
        candidats += [racine / "lib/qt6/moc", racine / "lib/qt6/libexec/moc"]
    candidats += [Path("/usr/lib/qt6/libexec/moc"), Path(f"/usr/lib/{platform.machine()}-linux-gnu/qt6/libexec/moc")]
    which = shutil.which("moc-qt6") or shutil.which("moc")
    if which:
        candidats.append(Path(which))
    return next((m for m in candidats if m.exists()), None)


# --- Bac à sable ----------------------------------------------------------------

@dataclass
class Bac:
    """Limites et isolement des processus lancés pour l'élève (compilateur et programme)."""
    uid: int | None = None  # compte sous lequel tourner (si le serveur est root)
    gid: int | None = None
    memoire_programme: int = 1 << 30  # octets d'espace d'adressage (RLIMIT_AS)
    memoire_compilation: int = 3 << 30
    processus: int = 64  # RLIMIT_NPROC, seulement avec un compte dédié (uid)
    fichier_max: int = 50_000_000
    temps_compilation: int = 120  # secondes (durée réelle)
    bwrap: str | None = None  # chemin de bubblewrap, s'il fonctionne
    masques: tuple = ()  # dossiers cachés au programme par bubblewrap (données du wiki)
    path: str = "/usr/local/bin:/usr/bin:/bin"
    arret: threading.Event | None = None  # arrête la compilation en cours (bouton Arrêter)

    def environnement(self, maison, plus=None):
        """Environnement vidé : rien des variables du serveur (clés, mots de passe)."""
        env = {"PATH": self.path, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": str(maison),
               "TMPDIR": str(maison), "TERM": "dumb"}
        for nom in ("CONDA_PREFIX", "LD_LIBRARY_PATH"):
            if nom in os.environ:
                env[nom] = os.environ[nom]
        env.update(plus or {})
        return env

    def popen(self, argv, *, cwd, env, lecture=(), ecriture=(), cpu, memoire, argv0=None, nproc=True):
        """(argv, options de subprocess) pour lancer ``argv`` dans le bac à sable."""
        def limites():
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            resource.setrlimit(resource.RLIMIT_FSIZE, (self.fichier_max, self.fichier_max))
            if memoire:
                resource.setrlimit(resource.RLIMIT_AS, (memoire, memoire))
            if self.uid is not None and nproc:
                resource.setrlimit(resource.RLIMIT_NPROC, (self.processus, self.processus))

        options = {"cwd": str(cwd), "env": env, "start_new_session": True, "preexec_fn": limites}
        if self.uid is not None:
            options.update(user=self.uid, group=self.gid if self.gid is not None else self.uid, extra_groups=[])
        if self.bwrap:
            argv = self.envelopper_bwrap(argv, cwd=cwd, env=env, lecture=lecture, ecriture=ecriture, argv0=argv0)
            options["env"] = {"PATH": self.path}
        return argv, options

    def envelopper_bwrap(self, argv, *, cwd, env, lecture, ecriture, argv0=None):
        bw = [self.bwrap, "--die-with-parent", "--new-session", "--unshare-all", "--ro-bind", "/", "/",
              "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        for d in self.masques:
            if Path(d).is_dir():
                bw += ["--tmpfs", str(d)]
        for d in lecture:
            bw += ["--ro-bind", str(d), str(d)]
        for d in ecriture:
            bw += ["--bind", str(d), str(d)]
        bw += ["--chdir", str(cwd), "--clearenv"]
        for k, v in env.items():
            bw += ["--setenv", k, v]
        if argv0:
            bw += ["--argv0", argv0]
        return bw + ["--", *argv]

    def preparer_dossier(self, dossier, mode=0o700):
        """Dossier de travail accessible au compte du bac à sable."""
        dossier = Path(dossier)
        dossier.mkdir(parents=True, exist_ok=True)
        if self.uid is not None:
            os.chown(dossier, self.uid, self.gid if self.gid is not None else self.uid)
        os.chmod(dossier, mode)
        return dossier


def bwrap_fonctionne(bwrap, uid=None, gid=None):
    """Vrai si bubblewrap peut créer son bac à sable ici (souvent refusé dans Docker)."""
    try:
        options = {}
        if uid is not None:
            options.update(user=uid, group=gid if gid is not None else uid, extra_groups=[])
        r = subprocess.run([bwrap, "--die-with-parent", "--unshare-all", "--ro-bind", "/", "/", "--dev", "/dev",
                            "--proc", "/proc", "--", "/bin/true"], capture_output=True, timeout=20,
                           stdin=subprocess.DEVNULL, **options)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def tuer(p):
    """Arrête le programme et tout ce qu'il a lancé (même groupe de processus).

    À n'appeler que tant que ``p`` n'est pas récolté (wait) : son numéro de groupe reste
    alors réservé."""
    if p.returncode is not None:
        return
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            p.kill()
        except ProcessLookupError:
            pass


def est_fini(pid):
    """Vrai si le processus (enfant) est terminé, sans le récolter : il reste « zombie »."""
    try:
        return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def attendre_sans_recolter(pid, delai):
    """Attend la fin du processus sans le récolter. Faux si le délai passe."""
    fin = time.monotonic() + delai
    while not est_fini(pid):
        if time.monotonic() > fin:
            return False
        time.sleep(0.02)
    return True


def processus_du_compte(uid):
    """Numéros des processus vivants (pas les zombies) qui tournent sous ce compte."""
    trouves = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                if d.stat().st_uid == uid and etat_processus(int(d.name))[0] not in ("Z", "X", None):
                    trouves.append(int(d.name))
            except OSError:
                continue
    return trouves


def _tuer_tout_le_compte():
    """Dans un processus d'aide déjà passé sous le compte du bac à sable : kill(-1) atteint
    d'un coup tous les processus de ce compte (sauf lui-même). Contrairement à « lister puis
    tuer », un programme qui change sans cesse de numéro (fork, puis le parent se termine)
    ne peut pas y échapper."""
    try:
        os.kill(-1, signal.SIGKILL)
    except OSError:
        pass


def nettoyer_compte(uid, gid=None):
    """Arrête tout ce qui tourne encore sous le compte du bac à sable (processus détachés).

    Vrai si plus rien ne tourne sous ce compte : il peut alors servir à un autre programme."""
    true = shutil.which("true") or "/bin/true"
    for essai in range(20):
        if not processus_du_compte(uid):
            return True
        try:
            subprocess.run([true], user=uid, group=gid if gid is not None else uid, extra_groups=[],
                           preexec_fn=_tuer_tout_le_compte, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env={}, cwd="/", timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(0.02 * (essai + 1))
    return not processus_du_compte(uid)


def nettoyer_temporaires(uid):
    """Efface ce que le compte du bac à sable a laissé dans les dossiers temporaires communs
    (sans bubblewrap, le programme y écrit) : rien ne passe d'un compte de l'atelier à l'autre.

    À n'appeler qu'une fois ``nettoyer_compte`` réussi (plus aucun processus du compte)."""
    for racine in ("/tmp", "/var/tmp", "/dev/shm", "/run/lock"):
        try:
            entrees = list(os.scandir(racine))
        except OSError:
            continue
        for e in entrees:
            try:
                s = e.stat(follow_symlinks=False)
                if s.st_uid != uid:
                    continue
                if stat.S_ISDIR(s.st_mode):
                    shutil.rmtree(e.path, ignore_errors=True)
                else:
                    os.unlink(e.path)
            except OSError:
                continue


def lancer(argv, *, bac, cwd, env, lecture=(), ecriture=(), cpu, memoire, timeout, argv0=None):
    """Lance un outil (compilateur, moc) dans le bac à sable. Renvoie (code, sortie + erreurs)."""
    argv, options = bac.popen(argv, cwd=cwd, env=env, lecture=lecture, ecriture=ecriture, cpu=cpu,
                              memoire=memoire, argv0=argv0, nproc=False)
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         **options)
    fin = time.monotonic() + timeout
    try:
        while True:
            try:
                sortie, _ = p.communicate(timeout=min(0.2, max(0.01, fin - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                arrete = bac.arret is not None and bac.arret.is_set()
                if not arrete and time.monotonic() < fin:
                    continue
                tuer(p)
                sortie, _ = p.communicate()
                fin_texte = "Compilation arrêtée." if arrete else f"Compilation arrêtée après {timeout} s."
                return -signal.SIGKILL, sortie.decode("utf-8", "replace") + f"\n{fin_texte}\n"
    finally:
        if p.poll() is None:
            tuer(p)
            p.wait()
    return p.returncode, sortie.decode("utf-8", "replace")


# --- En-tête précompilé des fragments -------------------------------------------

class Precompile:
    """En-tête précompilé de toute la bibliothèque standard (ENTETES), pour les fragments
    sans main() : construit en arrière-plan à la première utilisation, une fois par
    jeu d'options (clang : environ 20 Mo, g++ : environ 110 Mo)."""

    VARIANTES_MAX = 4

    def __init__(self, dossier):
        self.dossier = Path(dossier)
        self._etats = {}
        self._verrou = threading.Lock()

    def _cle(self, compilateur, options):
        return hashlib.sha256(repr((compilateur, tuple(options))).encode()).hexdigest()[:16]

    def options(self, compilateur, options):
        """Options à ajouter pour utiliser l'en-tête précompilé, ou None s'il n'est pas prêt."""
        cle = self._cle(compilateur, options)
        entete = self.dossier / cle / "prelude.hpp"
        suffixe = ".gch" if compilateur.famille == "gcc" else ".pch"
        with self._verrou:
            etat = self._etats.get(cle)
            if etat is None and (entete.parent / "pret").exists():
                etat = self._etats[cle] = "pret"
            if etat == "pret":
                return ["-include", str(entete)] if compilateur.famille == "gcc" else \
                    ["-include-pch", str(entete) + suffixe]
            if etat is None and len(self._etats) < self.VARIANTES_MAX:
                self._etats[cle] = "en cours"
                threading.Thread(target=self._construire, args=(cle, compilateur, list(options), entete, suffixe),
                                 daemon=True, name="atelier-precompile").start()
        return None

    def _construire(self, cle, compilateur, options, entete, suffixe):
        try:
            entete.parent.mkdir(parents=True, exist_ok=True)
            (entete.parent / "pret").unlink(missing_ok=True)
            entete.write_text("".join(f"#include <{e}>\n" for e in ENTETES), encoding="utf-8")
            os.chmod(entete.parent, 0o755)
            r = subprocess.run([compilateur.chemin, *options, "-x", "c++-header", str(entete),
                                "-o", str(entete) + suffixe], capture_output=True, timeout=600,
                               stdin=subprocess.DEVNULL, cwd=entete.parent)
            ok = r.returncode == 0
            if ok:
                os.chmod(str(entete) + suffixe, 0o644)
                (entete.parent / "pret").write_text("", encoding="utf-8")
        except (OSError, subprocess.SubprocessError):
            ok = False
        with self._verrou:
            self._etats[cle] = "pret" if ok else "echec"

    def invalider(self, compilateur, options):
        cle = self._cle(compilateur, options)
        with self._verrou:
            self._etats[cle] = "echec"
        shutil.rmtree(self.dossier / cle, ignore_errors=True)


# --- Compilation ----------------------------------------------------------------

@dataclass
class Atelier:
    """Ce qu'il faut pour compiler et exécuter : compilateur, bac à sable, précompilés."""
    compilateur: Compilateur
    bac: Bac = field(default_factory=Bac)
    precompile: Precompile | None = None
    # Autre compilateur (g++) pour //@ memoire, quand clang n'a pas les bibliothèques
    # des sanitizers (paquet libclang-rt-dev absent).
    secours: Compilateur | None = None


def preparer_qt(atelier, fichiers, dossier, env):
    """Lance moc sur les fichiers qui déclarent Q_OBJECT. Renvoie (sources en plus, messages).

    En-tête x.hpp : moc_x.cpp est compilé avec le reste. Source x.cpp : x.moc est créé, à inclure
    en fin de fichier (#include "x.moc"), comme dans un projet CMake avec AUTOMOC.
    """
    moc = None
    en_plus, messages = [], ""
    for nom, texte in fichiers.items():
        if not re.search(r"\bQ_OBJECT\b", sans_commentaires(texte)):
            continue
        moc = moc or trouver_moc()
        if moc is None:
            return [], "moc (Qt) est introuvable sur le serveur.\n"
        source = nom.endswith((".cpp", ".cc", ".cxx"))
        base = re.sub(r"\.\w+$", "", Path(nom).name)
        cible = str(Path(nom).with_name(f"{base}.moc" if source else f"moc_{base}.cpp"))
        code, sortie = lancer([str(moc), nom, "-o", cible], bac=atelier.bac, cwd=dossier, env=env,
                              ecriture=[dossier], cpu=60, memoire=atelier.bac.memoire_compilation, timeout=120)
        messages += sortie
        if code == 0 and not source:
            en_plus.append(cible)
        if source and f'"{base}.moc"' not in texte:
            messages += (f'{nom} : une classe avec Q_OBJECT dans un .cpp demande la ligne  #include "{base}.moc"  '
                         "tout à la fin du fichier.\n")
    return en_plus, messages


def compiler(atelier, fichiers, dossier, options, bibliotheques=(), inclure=None, prelude=None):
    """Compile ``fichiers`` ({nom: texte}) dans ``dossier`` en ./programme.

    bibliotheques : noms de BIBLIOTHEQUES ; inclure : dossier d'en-têtes en plus (celui du
    notebook) ; prelude : options de l'en-tête précompilé. Renvoie (ok, messages)."""
    for nom, texte in fichiers.items():
        chemin = dossier / nom
        chemin.parent.mkdir(parents=True, exist_ok=True)
        chemin.write_text(texte, encoding="utf-8")
        if atelier.bac.uid is not None:
            os.chown(chemin, atelier.bac.uid, atelier.bac.gid if atelier.bac.gid is not None else atelier.bac.uid)
            for parent in chemin.relative_to(dossier).parents:
                if str(parent) != ".":
                    os.chown(dossier / parent, atelier.bac.uid,
                             atelier.bac.gid if atelier.bac.gid is not None else atelier.bac.uid)
    sources = [n for n in fichiers if n.endswith((".cpp", ".cc", ".cxx"))]
    avant, apres = options_bibliotheques(tuple(bibliotheques))
    env = atelier.bac.environnement(dossier)
    avis = ""
    if "qt" in bibliotheques:
        en_plus, avis = preparer_qt(atelier, fichiers, dossier, env)
        sources += en_plus
    chemins = ["-I."] + ([f"-I{inclure}"] if inclure else [])
    lecture = [d for d in (inclure, atelier.precompile and atelier.precompile.dossier) if d]
    code, messages = lancer(
        [atelier.compilateur.chemin, *OPTIONS, *avant, *options, *(prelude or []), *chemins, *sources,
         "-o", "programme", *apres],
        bac=atelier.bac, cwd=dossier, env=env, lecture=lecture, ecriture=[dossier],
        cpu=atelier.bac.temps_compilation, memoire=atelier.bac.memoire_compilation,
        timeout=atelier.bac.temps_compilation)
    return code == 0, avis + messages


def envelopper(code, entetes=True):
    """Met un fragment sans main() dans un main(), pour pouvoir l'essayer."""
    inclusions, corps = [], []
    for ligne in code.split("\n"):
        est_include = re.match(r"\s*#\s*include\b", ligne)
        inclusions.append(ligne if est_include else "")
        corps.append("" if est_include else ligne)
    tete = "\n".join(f"#include <{e}>" for e in ENTETES) + "\n" if entetes else ""
    return (f'{tete}#line 1 "cellule.cpp"\n' + "\n".join(inclusions)
            + '\nint main() {\n#line 1 "cellule.cpp"\n' + "\n".join(corps) + "\n}\n")


SANITIZERS_ABSENTS = re.compile(r"libclang_rt\.(asan|ubsan)|cannot find -l(asan|ubsan)|libasan|libubsan")


def construire(atelier, cellule, dossier, inclure=None):
    """Compile. Renvoie (ok, messages, executable : bool)."""
    ok, messages, executable = _construire(atelier, cellule, dossier, inclure)
    if not ok and cellule.memoire and atelier.secours and SANITIZERS_ABSENTS.search(messages):
        autre = Atelier(atelier.secours, atelier.bac, None, None)
        return _construire(autre, cellule, dossier, inclure)
    return ok, messages, executable


def _construire(atelier, cellule, dossier, inclure=None):
    options = cellule.options + (MEMOIRE if cellule.memoire else [])
    plus = {"bibliotheques": cellule.bibliotheques, "inclure": inclure}
    if any(a_un_main(t) for t in cellule.fichiers.values()) or len(cellule.fichiers) != 1:
        ok, messages = compiler(atelier, cellule.fichiers, dossier, options, **plus)
        return ok, messages, ok

    # Fragment : d'abord comme contenu de main(), sinon comme définitions globales.
    nom, code = next(iter(cellule.fichiers.items()))
    souple = options + ["-Wno-unused"]
    prelude = None
    if atelier.precompile is not None and not cellule.bibliotheques:
        avant, _ = options_bibliotheques(())
        prelude = atelier.precompile.options(atelier.compilateur, [*OPTIONS, *avant, *souple])

    def essayer(texte):
        ok, messages = compiler(atelier, {"cellule.cpp": texte}, dossier, souple, prelude=prelude, **plus)
        return ok, messages

    def entetes():
        return "" if prelude else "\n".join(f"#include <{e}>" for e in ENTETES) + "\n"

    ok, messages = essayer(envelopper(code, entetes=prelude is None))
    if not ok and prelude and re.search(r"precompiled header|PCH file|\.gch", messages, re.I):
        atelier.precompile.invalider(atelier.compilateur, [*OPTIONS, *souple])
        prelude = None
        ok, messages = essayer(envelopper(code))
    if ok:
        return True, messages, True
    ok2, messages2 = essayer(f'{entetes()}#line 1 "{nom}"\n{code}\nint main() {{}}\n')
    if ok2:
        return True, messages2, False
    # Deux échecs : on montre l'essai le plus proche d'un code correct.
    moins = min((messages, messages2), key=lambda m: len(re.findall(r"error:", m)))
    return False, moins, False


# --- Exécution ------------------------------------------------------------------

# Appels système de lecture (read, pread64, readv) selon le processeur : un programme
# bloqué dans l'un d'eux sur l'entrée standard (descripteur 0) attend le clavier.
LECTURES = {
    "x86_64": {0, 17, 19}, "amd64": {0, 17, 19},
    "aarch64": {63, 65, 67}, "arm64": {63, 65, 67}, "riscv64": {63, 65, 67},
    "armv7l": {3, 145, 180}, "armv6l": {3, 145, 180}, "i686": {3, 145, 180},
}


def descendants(pid):
    """Le processus et ceux qu'il a lancés (bubblewrap lance le programme comme petit-enfant)."""
    vus, a_voir = [], [pid]
    while a_voir and len(vus) < 64:
        p = a_voir.pop()
        vus.append(p)
        try:
            for tache in Path(f"/proc/{p}/task").iterdir():
                a_voir += [int(x) for x in (tache / "children").read_text().split()]
        except (OSError, ValueError):
            pass
    return vus


def etat_processus(pid):
    """(état, temps de calcul en tops) d'après /proc/<pid>/stat, lisible par tous."""
    try:
        texte = Path(f"/proc/{pid}/stat").read_text()
        champs = texte[texte.rindex(")") + 2:].split()
        return champs[0], int(champs[11]) + int(champs[12])
    except (OSError, ValueError, IndexError):
        return None, 0


class Clavier:
    """Repère qu'un programme attend une saisie sur std::cin.

    Exact quand /proc/<pid>/syscall est lisible (même compte que le serveur) ; sinon
    (programme sous un autre compte), estimé : endormi, sans calcul ni affichage."""

    def __init__(self, pid):
        self.pid = pid
        self.lectures = LECTURES.get(platform.machine().lower(), {0})
        self.cpu = None

    def attend(self):
        pids = descendants(self.pid)
        exact = None
        for p in pids:
            try:
                champs = Path(f"/proc/{p}/syscall").read_text().split()
            except OSError:
                continue
            if exact is None:
                exact = False
            try:
                if int(champs[0]) in self.lectures and int(champs[1], 16) == 0:
                    return True
            except (ValueError, IndexError):
                pass
        if exact is not None:
            return False
        etats = [etat_processus(p) for p in pids]
        cpu = sum(c for _, c in etats)
        immobile = self.cpu == cpu and all(e in ("S", None) for e, _ in etats)
        self.cpu = cpu
        return immobile


def images_du_dossier(dossier):
    """{chemin: (date, taille)} des images d'un dossier (pas de ses sous-dossiers)."""
    etat = {}
    try:
        fichiers = list(Path(dossier).iterdir())
    except OSError:
        return etat
    for f in fichiers:
        try:
            if f.suffix.lower() in IMAGES and f.is_file() and not f.is_symlink():
                s = f.stat()
                etat[f] = (s.st_mtime_ns, s.st_size)
        except OSError:
            continue
    return etat


def images_nouvelles(dossier, avant):
    """Images créées ou modifiées depuis l'état `avant`, de la plus ancienne à la plus récente."""
    apres = images_du_dossier(dossier)
    return sorted((f for f, e in apres.items() if avant.get(f) != e), key=lambda f: (apres[f][0], f.name))


@dataclass
class Fin:
    code: int
    sortie: str  # sortie standard complète
    raison: str = ""  # "", "temps", "sortie", "attente", "arret", "duree", "saisie", "quota"


def executer(atelier, dossier, cwd, *, entree=None, temps=TEMPS_DEFAUT, memoire=False, sur_sortie=None,
             saisies=None, arret=None, sur_attente=None, arguments=(), qt=False, lecture=(), ecriture=(),
             attente_max=300, duree_max=900, quota=None, fichier_max=None):
    """Exécute ``dossier/programme`` dans ``cwd``.

    entree    : texte complet de std::cin (puis fin de saisie), ou None : lignes lues dans `saisies`
    saisies   : queue.Queue de lignes (str) ; None dans la file = fin de saisie (Ctrl+D)
    sur_sortie: fonction (flux, texte) appelée en direct, flux = "stdout", "stderr" ou "stdin" (écho)
    arret     : threading.Event pour arrêter le programme
    sur_attente : fonction (bool) appelée quand le programme se met à attendre le clavier, ou cesse
    qt        : programme Qt, qui travaille hors écran (aucune fenêtre ne s'ouvre sur un serveur)
    lecture, ecriture : dossiers en plus visibles dans bubblewrap (lecture seule, ou écriture)
    quota     : fonction appelée quatre fois par seconde environ, vraie si les fichiers écrits
                dépassent la place permise (le programme est alors arrêté, raison "quota")
    fichier_max : taille maximale d'un fichier écrit (octets), si plus petite que celle du bac

    Rien ici ne bloque : l'écriture vers std::cin attend que le programme lise, et les
    contrôles (arrêt, durée, saisies) continuent même si le programme a fermé ses sorties.
    """
    bac = atelier.bac
    if fichier_max is not None and fichier_max < bac.fichier_max:
        bac = replace(bac, fichier_max=max(1, int(fichier_max)))
    plus = {}
    symboles = shutil.which("llvm-symbolizer") or shutil.which("addr2line")
    if symboles:
        plus["ASAN_OPTIONS"] = f"external_symbolizer_path={symboles}:allow_addr2line=1:print_legend=0"
        plus["UBSAN_OPTIONS"] = f"external_symbolizer_path={symboles}:allow_addr2line=1:print_stacktrace=0"
    if memoire and bac.uid is not None:
        # LeakSanitizer a besoin de ptrace, souvent refusé dans un conteneur : rapport sans fuites.
        plus["ASAN_OPTIONS"] = plus.get("ASAN_OPTIONS", "") + ":detect_leaks=0"
    if qt:
        plus["QT_QPA_PLATFORM"] = "offscreen"
        plus["QT_LOGGING_RULES"] = "qt.qpa.*=false"
        racine = prefixe()
        if racine is not None:
            plus["QT_PLUGIN_PATH"] = str(racine / "lib/qt6/plugins")
    env = bac.environnement(cwd, plus)
    programme = str(Path(dossier) / "programme")
    argv, options = bac.popen([programme, *arguments], cwd=cwd, env=env, lecture=[dossier, *lecture],
                              ecriture=[cwd, *ecriture], cpu=temps, argv0="./programme",
                              memoire=None if memoire else bac.memoire_programme)
    if not bac.bwrap:
        # argv[0] = « ./programme », comme dans un terminal (et dans les corrigés).
        argv = ["./programme", *arguments]
        options["executable"] = programme
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
    os.set_blocking(p.stdin.fileno(), False)
    sortie, total, echo, raison = [], 0, 0, ""
    debut = time.monotonic()
    # Hors écran, personne ne peut fermer la fenêtre : un app.exec() oublié tournerait sans fin.
    echeance = debut + max(3 * temps, 30) if qt else None
    activite = debut
    rapport = RapportMemoire(str(dossier))
    decodeurs = {p.stdout: ("stdout", bytearray()), p.stderr: ("stderr", bytearray())}
    ouverts = set(decodeurs)  # sorties pas encore fermées par le programme
    clavier = Clavier(p.pid)
    attend, controle, controle_quota, intervalle_quota, fini_depuis = False, 0.0, debut, 0.25, None
    a_ecrire = bytearray()  # vers std::cin, pas encore lu par le programme
    etat = {"ecoute": False, "fermer": False}  # stdin surveillé en écriture ; fermer une fois tout envoyé

    def emettre(flux, tampon, fin=False):
        if (memoire or qt) and flux == "stderr":  # ligne par ligne, pour filtrer
            coupe = len(tampon) if fin else tampon.rfind(b"\n") + 1
            texte = bytes(tampon[:coupe]).decode("utf-8", "replace")
            del tampon[:coupe]
            if memoire:
                texte = rapport.filtrer(texte)
            if qt:
                texte = "".join(x for x in texte.splitlines(keepends=True) if "This plugin does not support" not in x)
            if texte and sur_sortie:
                sur_sortie(flux, texte)
            return
        # Ne coupe pas un caractère UTF-8 arrivé en deux morceaux.
        coupe = len(tampon)
        if not fin:
            for i in range(1, min(4, len(tampon) + 1)):
                octet = tampon[-i]
                if octet & 0xC0 == 0x80:
                    continue
                besoin = 4 if octet >= 0xF0 else 3 if octet >= 0xE0 else 2 if octet >= 0xC0 else 1
                if besoin > i:
                    coupe -= i
                break
        texte = bytes(tampon[:coupe]).decode("utf-8", "replace")
        del tampon[:coupe]
        if texte:
            if flux == "stdout":
                sortie.append(texte)
            if sur_sortie:
                sur_sortie(flux, texte)

    try:
        with selectors.DefaultSelector() as sel:

            def ecouter_entree(oui):
                if oui != etat["ecoute"]:
                    if oui:
                        sel.register(p.stdin, selectors.EVENT_WRITE)
                    else:
                        sel.unregister(p.stdin)
                    etat["ecoute"] = oui

            def fermer_entree():
                ecouter_entree(False)
                a_ecrire.clear()
                try:
                    p.stdin.close()
                except OSError:
                    pass

            def envoyer():
                """Écrit vers std::cin ce que le programme peut recevoir maintenant, sans attendre."""
                if p.stdin.closed:
                    a_ecrire.clear()
                    return
                while a_ecrire:
                    try:
                        n = os.write(p.stdin.fileno(), a_ecrire[:65536])
                    except BlockingIOError:
                        break
                    except OSError:  # le programme a fermé son entrée (ou s'est terminé)
                        fermer_entree()
                        return
                    del a_ecrire[:n]
                if a_ecrire:
                    ecouter_entree(True)
                else:
                    ecouter_entree(False)
                    if etat["fermer"]:
                        fermer_entree()

            for tube in decodeurs:
                sel.register(tube, selectors.EVENT_READ)
            if entree is not None:
                a_ecrire += entree.encode()
                etat["fermer"] = True
                envoyer()
            while ouverts or not est_fini(p.pid):
                if sel.get_map():
                    prets = sel.select(timeout=0.05)
                else:  # sorties fermées, rien à écrire : on surveille quand même (arrêt, saisies...)
                    time.sleep(0.05)
                    prets = []
                lu = False
                for cle, _ in prets:
                    if cle.fileobj is p.stdin:
                        envoyer()
                        continue
                    donnees = os.read(cle.fileobj.fileno(), 65536)
                    flux, tampon = decodeurs[cle.fileobj]
                    tampon += donnees
                    emettre(flux, tampon, fin=not donnees)
                    if not donnees:
                        sel.unregister(cle.fileobj)
                        ouverts.discard(cle.fileobj)
                    total += len(donnees)
                    lu = True
                maintenant = time.monotonic()
                if lu:
                    activite = maintenant
                if total > SORTIE_MAX:
                    raison = "sortie"
                    break
                if echeance and maintenant > echeance:
                    raison = "attente"
                    break
                if arret is not None and arret.is_set():
                    raison = "arret"
                    break
                if maintenant - debut > duree_max:
                    raison = "duree"
                    break
                # Lignes tapées dans le navigateur (tant que le programme lit ce qu'on lui envoie).
                while (saisies is not None and not p.stdin.closed and not etat["fermer"]
                       and len(a_ecrire) < ENTREE_EN_ATTENTE):
                    try:
                        ligne = saisies.get_nowait()
                    except queue.Empty:
                        break
                    activite = maintenant
                    if ligne is None:
                        if sur_sortie:
                            sur_sortie("stdin", "^D\n")
                        etat["fermer"] = True
                        envoyer()
                        break
                    if sur_sortie and echo < ECHO_MAX:
                        sur_sortie("stdin", ligne + "\n")
                        echo += len(ligne) + 1
                    a_ecrire += (ligne + "\n").encode()
                    envoyer()
                # Place prise par les fichiers écrits : contrôlée même si le programme affiche sans
                # arrêt, quatre fois par seconde (moins souvent si le dossier est long à parcourir).
                if quota is not None and maintenant - controle_quota >= intervalle_quota:
                    if quota():
                        raison = "quota"
                        break
                    controle_quota = time.monotonic()
                    intervalle_quota = max(0.25, 5 * (controle_quota - maintenant))
                if lu or maintenant - controle < 0.2:
                    continue
                controle = maintenant  # contrôles espacés de 0,2 s, quand rien n'arrive
                # Programme fini, mais un processus qu'il a lancé garde la sortie ouverte :
                # on lit encore un instant ce qui reste, puis on s'arrête.
                if fini_depuis is None and est_fini(p.pid):
                    fini_depuis = maintenant
                if fini_depuis is not None:
                    if maintenant - fini_depuis > 0.5:
                        break
                    continue
                if p.stdin.closed or a_ecrire:
                    continue
                attend_maintenant = clavier.attend()
                if attend_maintenant != attend:
                    attend = attend_maintenant
                    if sur_attente:
                        sur_attente(attend)
                if attend and maintenant - activite > attente_max:
                    raison = "saisie"
                    break
        if raison:
            tuer(p)
        if not attendre_sans_recolter(p.pid, 5.0):
            raison = raison or "duree"
        # Le processus principal est fini mais pas encore récolté : son numéro de groupe
        # ne peut pas être réutilisé, on peut arrêter sans risque ce qu'il a laissé tourner.
        tuer(p)
        code = p.wait()
    finally:
        if p.returncode is None:
            tuer(p)
            p.wait()
        for tube in (p.stdin, p.stdout, p.stderr):
            try:
                tube.close()
            except OSError:
                pass
        if attend and sur_attente:
            sur_attente(False)
    if code == -signal.SIGXCPU or (code == -signal.SIGKILL and not raison):
        raison = "temps"
    return Fin(code, "".join(sortie), raison)


# --- Rapports d'AddressSanitizer ----------------------------------------------

class RapportMemoire:
    """Garde l'essentiel d'un rapport : le type d'erreur et les lignes de la cellule."""

    TYPES = [
        ("heap-use-after-free", "tu utilises une zone mémoire déjà libérée (pointeur ou référence pendante)."),
        ("heap-buffer-overflow", "tu sors des limites d'un tableau alloué dynamiquement (ou d'un std::vector)."),
        ("stack-buffer-overflow", "tu sors des limites d'un tableau local."),
        ("global-buffer-overflow", "tu sors des limites d'un tableau global ou d'une chaîne littérale."),
        ("stack-use-after", "tu utilises une variable locale qui n'existe plus (référence ou pointeur pendant)."),
        ("double-free", "tu libères deux fois la même zone (delete en double, ou copie superficielle)."),
        ("alloc-dealloc-mismatch", "new va avec delete, new[] avec delete[]."),
        ("stack-overflow", "la pile est pleine : récursion sans fin ?"),
        ("detected memory leaks", "fuite : un new n'a pas son delete."),
        ("SEGV", "accès à une adresse interdite (pointeur nul ?)."),
    ]

    def __init__(self, dossier):
        self.dossier, self.actif, self.muet = dossier, False, False

    def filtrer(self, texte):
        garde = []
        for ligne in texte.splitlines(keepends=True):
            if re.search(r"ERROR: (Address|Leak)Sanitizer", ligne):
                self.actif = True
                garde.append(re.sub(r"^==\d+==", "", ligne))
                garde += [f"💡 {aide}\n" for t, aide in self.TYPES if t in ligne][:1]
                continue
            if self.actif:
                if ligne.startswith("Shadow bytes around"):
                    self.muet = True
                cadre = re.match(r"\s+#\d+ ", ligne)
                if self.muet or ligne.startswith(("==", "SUMMARY")) or (cadre and self.dossier not in ligne):
                    continue
                ligne = re.sub(r"(\s+)#\d+ 0x\w+ in ", r"\1→ ", ligne)
            elif re.match(r"=+$", ligne):
                continue
            garde.append(ligne.replace(self.dossier + "/", ""))
        return "".join(garde)


# --- Explications en français -------------------------------------------------

INDICES = [
    (r"expected ';'", "Il manque un point-virgule, souvent à la fin de la ligne précédente."),
    (r"expected '\}'|extraneous closing brace|expected '}'", "Accolades mal appariées : compte les { et les }."),
    (r"use of undeclared identifier|was not declared in this scope|no member named '\w+' in namespace 'std'|"
     r"no type named '\w+' in namespace 'std'|is not a member of 'std'|does not name a type",
     "Nom inconnu : faute de frappe, majuscule, std:: oublié, #include manquant, ou déclaration placée plus bas."),
    (r"cannot be narrowed|narrowing conversion", "Conversion avec perte refusée par les accolades {} : change le type ou utilise static_cast."),
    (r"undefined reference", "Erreur de liaison : la fonction est déclarée, mais sa définition est introuvable."),
    (r"multiple definition", "Erreur de liaison : la même fonction est définie deux fois (règle de définition unique)."),
    (r"redefinition of", "Ce nom est défini deux fois dans la même portée."),
    (r"no matching (function|constructor|member function)",
     "Aucune version de la fonction n'accepte ces arguments : compare leur nombre et leurs types."),
    (r"is a private member|is a protected member|is private within this context|is protected within this context",
     "Membre privé ou protégé : passe par une fonction publique de la classe."),
    (r"const-qualified|not marked const|marked const|discards qualifiers",
     "Problème de const : tu modifies un objet constant, ou une fonction membre devrait être marquée const."),
    (r"abstract class|abstract type", "Classe abstraite : il reste une fonction virtuelle pure à redéfinir (signature identique, const compris)."),
    (r"call to deleted|implicitly-deleted|use of deleted function", "Copie (ou fonction) interdite : utilise une référence ou std::move."),
    (r"invalid operands to binary expression|no match for 'operator", "Cet opérateur n'existe pas pour ces types."),
    (r"file not found|No such file or directory", "Fichier d'en-tête introuvable : vérifie le nom (ou la ligne //@ fichier correspondante)."),
]


def indice_compilation(messages):
    """Explique la première erreur reconnue."""
    for ligne in messages.split("\n"):
        if "error:" in ligne or "undefined reference" in ligne or "multiple definition" in ligne:
            for motif, aide in INDICES:
                if re.search(motif, re.sub(r"\x1b\[[0-9;]*m", "", ligne)):
                    return aide
    return ""


def message_fin(code, raison, temps, memoire):
    if raison == "temps":
        return (f"Arrêté après {temps} s de calcul : boucle infinie ? "
                f"(Sinon, ajoute en tête : //@ temps {temps * 6})")
    if raison == "sortie":
        return "Arrêté : beaucoup trop d'affichage. Boucle infinie ?"
    if raison == "attente":
        return ("Arrêté : le programme attendait sans fin. Sur le serveur, personne ne ferme la fenêtre, donc "
                "app.exec() ne rend jamais la main : termine par atelier::executer(app, fenetre).")
    if raison == "arret":
        return "Programme arrêté à ta demande."
    if raison == "saisie":
        return "Arrêté : le programme attendait une saisie depuis trop longtemps."
    if raison == "duree":
        return "Arrêté : le programme tournait depuis trop longtemps."
    if raison == "quota":
        return ("Arrêté : les fichiers créés par tes programmes dépassent la place permise. "
                "Vide le dossier fichiers_crees (en bas de la page).")
    conseil = "" if memoire else " Ajoute //@ memoire en tête de cellule pour localiser l'erreur."
    connus = {
        -signal.SIGSEGV: "Erreur de segmentation : accès à une adresse interdite (pointeur nul ou pendant, "
                         "indice hors limites, récursion infinie)." + conseil,
        -signal.SIGABRT: "Programme interrompu par abort() : exception non attrapée, assert faux ou mémoire corrompue.",
        -signal.SIGFPE: "Erreur arithmétique : division entière par zéro.",
        -signal.SIGILL: "Instruction illégale : comportement indéfini (par exemple une fonction qui oublie son return).",
        -signal.SIGTRAP: "Programme interrompu : comportement indéfini détecté.",
        -signal.SIGBUS: "Erreur de bus : accès mémoire invalide.",
        -signal.SIGXFSZ: "Fichier trop gros : le programme a dépassé la taille permise.",
    }
    if code in connus:
        return connus[code]
    if code < 0:
        return f"Programme tué par le signal {-code}."
    return f"Le programme a renvoyé {code} (0 = succès)." if code else ""


# --- Vérification des exercices -----------------------------------------------

def _simplifier(texte):
    texte = unicodedata.normalize("NFKD", texte.casefold())
    return re.findall(r"[^\W_]+", "".join(c for c in texte if not unicodedata.combining(c)))


def _nombres(texte):
    return [float(n) for n in re.findall(r"(?<![\w.])-?\d+(?:\.\d+)?", texte)]


def _sous_suite(petite, grande):
    reste = iter(grande)
    return all(any(abs(a - b) <= 1e-4 * max(1, abs(a)) for b in reste) for a in petite)


def _memes_nombres(a, b):
    return len(a) == len(b) and all(abs(x - y) <= 1e-4 * max(1, abs(x)) for x, y in zip(a, b))


def comparer(obtenu, attendu):
    """Sortie du programme face à celle du corrigé :

    "identique" ; "valeurs" : les mêmes nombres dans le même ordre, seul le texte diffère ;
    "proche" : les nombres attendus y sont avec d'autres en plus, ou il en manque quelques-uns
    (une boucle qui fait un tour de trop ou de moins, ou des nombres dans les messages) : à
    comparer soi-même, sans note automatique ; "different"."""
    if "\n".join(l.rstrip() for l in obtenu.strip().split("\n")) == \
       "\n".join(l.rstrip() for l in attendu.strip().split("\n")):
        return "identique"
    a, b = _nombres(obtenu), _nombres(attendu)
    if not b:
        return "identique" if _simplifier(obtenu) == _simplifier(attendu) else "different"
    if _simplifier(obtenu) == _simplifier(attendu) and a == b:
        return "identique"
    if _memes_nombres(a, b):
        return "valeurs"
    if a and (_sous_suite(b, a) or (len(a) >= 0.7 * len(b) and _sous_suite(a, b))):
        return "proche"
    return "different"
