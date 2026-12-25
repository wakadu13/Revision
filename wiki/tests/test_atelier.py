"""Atelier C++ : notebooks du coffre (wiki/cahiers.py), pages et API (wiki/atelier_vues.py),
exécution des cellules (wiki/atelier.py, wiki/atelier_moteur.py)."""

import fcntl
import functools
import json
import os
import threading
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from wiki import atelier, atelier_moteur, cahiers
from wiki.models import ExerciceAtelier, ReponseCellule
from wiki.vault import get_vault

from .base import WikiTestCase

COMPILATEUR = atelier_moteur.trouver_compilateur("")


def cellule(genre, source, ident=None, sorties=None):
    c = {"cell_type": genre, "metadata": {}, "source": source}
    if ident:
        c["id"] = ident
    if genre == "code":
        c["outputs"] = sorties or []
        c["execution_count"] = None
    return c


def notebook(cellules, noyau="cpp20-programmes", langage="c++"):
    return json.dumps({"cells": cellules, "metadata": {"kernelspec": {"name": noyau, "language": langage,
                                                                      "display_name": noyau}},
                       "nbformat": 4, "nbformat_minor": 5})


# Un chapitre du tutoriel, en petit.
TUTO = [
    cellule("markdown", "# Chapitre 1 : Les bases\n\n> Objectif", "01-000"),
    cellule("markdown", "## 1.1 Afficher\n\nVoir [la suite](02-suite.ipynb) et $x^2$.", "01-001"),
    cellule("code", '#include <iostream>\nint main() { std::cout << "Bonjour\\n"; }', "01-002",
            [{"output_type": "stream", "name": "stdout", "text": ["Bonjour\n"]}]),
    cellule("markdown", "## Exercices", "01-003"),
    cellule("markdown", "### Exercice 1.1 — Le double\n\nAffiche le double.", "01-004"),
    cellule("code", "//@ verifier 1.1\n#include <iostream>\n\nint main()\n{\n    // À toi de jouer !\n\n    return 0;\n}\n",
            "01-005"),
    cellule("markdown", "✍️ **Ma réponse** :\n\n- ", "01-006"),
    cellule("markdown", "<details>\n<summary>Voir la correction</summary>\n\n```cpp\nint main() {}\n```\n\n</details>",
            "01-007"),
    cellule("code", "//@ bilan 1.1", "bilan-1-1"),
    cellule("markdown", "### Exercice 1.2 — Questions\n\n1. Pourquoi ?", "01-008"),
]
CORRIGES = {"1.1": {"stable": True, "essais": [{"entree": "7\n", "sortie": "Entre un entier : Le double de 7 est 14\n"}]}}
DOUBLE = ('//@ verifier 1.1\n#include <iostream>\nint main()\n{\n    std::cout << "Entre un entier : ";\n'
          '    int n{};\n    std::cin >> n;\n    std::cout << "Le double de " << n << " est " << 2 * n << "\\n";\n}\n')


class CahiersTests(WikiTestCase):
    """Lecture d'un notebook : étapes, exercices, sorties, liens."""

    def setUp(self):
        super().setUp()
        self.write("cpp/01-bases.ipynb", notebook(TUTO))
        self.write("cpp/02-suite.ipynb", notebook([cellule("markdown", "# Chapitre 2", "02-000"),
                                                   cellule("markdown", "### Exercice 2.1 — X\n\nÉnoncé", "02-001")]))

    def test_etapes_comme_l_atelier_du_tutoriel(self):
        c = cahiers.charger(get_vault(), "cpp/01-bases.ipynb")
        self.assertEqual(c.titre, "Chapitre 1 : Les bases")
        self.assertTrue(c.numerote)
        self.assertEqual(c.mode, "programmes")
        titres = [(e["titre"], e["exercice"]) for e in c.etapes]
        # Le titre seul « ## Exercices » rejoint l'exercice suivant ; la première étape devient « Introduction ».
        self.assertEqual(titres, [("Introduction", None), ("1.1 Afficher", None),
                                  ("Exercice 1.1 — Le double", "1.1"), ("Exercice 1.2 — Questions", "1.2")])
        self.assertEqual([x["id"] for x in c.etapes[2]["cellules"]][:2], ["01-003", "01-004"])
        self.assertEqual(c.exercices()[0], ("1.1", "Exercice 1.1 — Le double", "01-004"))
        self.assertTrue(cahiers.est_bilan(c.cellule("bilan-1-1")))
        self.assertTrue(cahiers.est_reponse(c.cellule("01-006")["source"]))
        self.assertEqual(c.cellule("01-002")["sorties"], [{"t": "stdout", "x": "Bonjour\n"}])

    def test_td_exercices_par_identifiant_de_cellule(self):
        self.write("td/TD1.ipynb", notebook([
            cellule("markdown", "# __OUTILS__\n# _TD 1 : Images_", "td-titre"),
            cellule("markdown", "## __Question 1.1__ : Lire une image\n\nÉcrire...", "q1"),
            cellule("code", "int main() {}", "q1-rep"),
            cellule("markdown", "## Rappel\n\ntexte", "rappel"),
        ]))
        c = cahiers.charger(get_vault(), "td/TD1.ipynb")
        self.assertEqual(c.titre, "TD 1 : Images")
        self.assertFalse(c.numerote)
        self.assertEqual([e["exercice"] for e in c.etapes], [None, "q1", None])

    def test_anciens_notebooks_sans_identifiants_et_noyaux(self):
        self.write("a.ipynb", notebook([cellule("markdown", "# A"), cellule("code", "x = 1")], "python3", "python"))
        self.write("b.ipynb", notebook([cellule("code", "int x = 1;")], "xcpp17", "c++"))
        vault = get_vault()
        a = cahiers.charger(vault, "a.ipynb")
        self.assertEqual([c["id"] for c in a.cellules], ["cellule-0", "cellule-1"])
        self.assertEqual(a.mode, "lecture")
        self.assertEqual(cahiers.charger(vault, "b.ipynb").mode, "interprete")
        self.write("c.ipynb", "pas du json")
        with self.assertRaises(cahiers.CahierInvalide):
            cahiers.charger(get_vault(), "c.ipynb")

    def test_catalogue_et_corriges_du_dossier(self):
        self.write("cpp/outils/kernels/corriges.json", json.dumps(CORRIGES))
        vault = get_vault()
        c = cahiers.charger(vault, "cpp/01-bases.ipynb")
        self.assertEqual(cahiers.trouver_exercice(vault, c, "2.1"), ("cpp/02-suite.ipynb", "2.1"))
        self.assertIsNone(cahiers.trouver_exercice(vault, c, "9.9"))
        self.assertEqual(cahiers.corriges(vault, c)["1.1"]["essais"][0]["entree"], "7\n")

    def test_sorties_du_notebook_et_export(self):
        evenements = cahiers.depuis_notebook([
            {"output_type": "stream", "name": "stderr", "text": "\x1b[31mattention\x1b[0m"},
            {"output_type": "error", "ename": "Compilation impossible.", "evalue": "💡 indice", "traceback": ["x"]},
            {"output_type": "display_data", "data": {"text/markdown": "**ok**", "text/plain": "ok"}, "metadata": {}},
            {"output_type": "display_data", "data": {"image/png": "iVBO\nRw==", "text/plain": "img.png"},
             "metadata": {"atelier": {"titre": "img.png"}}},
        ])
        self.assertEqual(evenements[0], {"t": "stderr", "x": "attention"})
        self.assertEqual(evenements[2], {"t": "carte", "md": "**ok**"})
        self.assertEqual(evenements[3]["data"], "iVBORw==")
        affiches = cahiers.pour_affichage(get_vault(), "cpp/01-bases.ipynb", evenements)
        self.assertIn("<strong>ok</strong>", affiches[2]["html"])
        retour = cahiers.vers_notebook(evenements)
        self.assertEqual(retour[0], {"output_type": "stream", "name": "stderr", "text": "attention"})
        self.assertEqual(retour[3]["data"]["image/png"], "iVBORw==")

    def test_limites_des_sorties_gardees(self):
        gros = cahiers.limiter([{"t": "stdout", "x": "a" * 150_000}, {"t": "stdout", "x": "b" * 150_000}])
        self.assertEqual(len(gros), 2)
        self.assertEqual(len(gros[0]["x"]), cahiers.TEXTE_MAX)
        self.assertIn("coupée", gros[1]["x"])

    def test_notebook_dans_l_arborescence_et_les_liens(self):
        vault = get_vault()
        piece = vault.attachments["cpp/01-bases.ipynb"]
        self.assertEqual(piece.view_url, "/cahier/cpp/01-bases.ipynb")
        self.assertEqual(piece.badge, "Notebook")
        dossier = next(f for f in vault.tree["folders"] if f["name"] == "cpp")
        self.assertIn(piece, dossier["files"])
        self.write("Accueil.md", "Voir [[01-bases.ipynb]] et [le TD](cpp/02-suite.ipynb).")
        html = self.html("Accueil")
        self.assertIn('href="/cahier/cpp/01-bases.ipynb"', html)
        self.assertIn('href="/cahier/cpp/02-suite.ipynb"', html)

    def test_comparer_les_sorties(self):
        attendu = "Entre un entier : Le double de 7 est 14\n"
        self.assertEqual(atelier_moteur.comparer("Entre un entier : Le double de 7 est 14  \n", attendu), "identique")
        self.assertEqual(atelier_moteur.comparer("Saisis : le double de 7 vaut 14\n", attendu), "valeurs")
        # Les nombres attendus avec d'autres en plus (ou un en moins) : à comparer, pas réussi.
        self.assertEqual(atelier_moteur.comparer("Essai 1 : le double de 7 est 14\n", attendu), "proche")
        self.assertEqual(atelier_moteur.comparer("Le double de 8 est 16\n", attendu), "different")

    def test_markdown_dans_details(self):
        html = cahiers.rendre_markdown(get_vault(), "cpp/01-bases.ipynb", TUTO[7]["source"])
        self.assertIn('<code class="language-cpp">', html)
        self.assertNotIn("```", html)


class PagesTests(WikiTestCase):
    def setUp(self):
        super().setUp()
        self.write("cpp/01-bases.ipynb", notebook(TUTO))
        self.write("cpp/corriges.json", json.dumps(CORRIGES))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        override = override_settings(WIKI_CPP_DOSSIER=Path(d.name), WIKI_CPP_PRECOMPILE=False)
        override.enable()
        self.addCleanup(override.disable)
        atelier.reinitialiser()
        self.addCleanup(atelier.reinitialiser)

    def donnees(self, reponse):
        texte = reponse.content.decode()
        debut = texte.index('<script id="cahier-donnees" type="application/json">') + len(
            '<script id="cahier-donnees" type="application/json">')
        return json.loads(texte[debut:texte.index("</script>", debut)])

    def test_parcours(self):
        ExerciceAtelier.objects.create(player="lecteur", cahier="cpp/01-bases.ipynb", exercice="1.1",
                                       etat=ExerciceAtelier.REVOIR, essais=1)
        r = self.client.get(reverse("wiki:atelier"))
        self.assertContains(r, "Chapitre 1 : Les bases")
        self.assertContains(r, "/ 2 exercices réussis")
        self.assertContains(r, "À refaire (1)")
        self.assertContains(r, "Prochain : Exercice 1.2 — Questions")
        self.assertContains(r, 'href="/atelier/"')  # lien du menu

    def test_page_du_notebook(self):
        r = self.client.get("/cahier/cpp/01-bases.ipynb")
        self.assertEqual(r.status_code, 200)
        d = self.donnees(r)
        self.assertEqual(d["chemin"], "cpp/01-bases.ipynb")
        self.assertFalse(d["executable"])  # un simple lecteur n'exécute pas
        self.assertIn("demande à un admin", d["raison"])
        etape = d["etapes"][2]
        self.assertEqual(etape["exercice"], "1.1")
        code = next(c for c in etape["cellules"] if c["type"] == "code" and not c["bilan"])
        self.assertIn("À toi de jouer", code["source"])
        self.assertIn("atelier.js", r.content.decode())
        self.assertEqual(self.client.get("/cahier/cpp/absent.ipynb").status_code, 404)
        self.write("cpp/abime.ipynb", "{")
        self.assertEqual(self.client.get("/cahier/cpp/abime.ipynb").status_code, 422)

    def api(self, nom, corps):
        return self.client.post(reverse(nom), json.dumps(corps), content_type="application/json")

    def test_reponses_gardees_pour_le_compte(self):
        r = self.api("wiki:atelier_cellule", {"chemin": "cpp/01-bases.ipynb", "cellule": "01-005", "source": "int main(){}"})
        self.assertEqual(r.json(), {"ok": True})
        r = self.api("wiki:atelier_cellule", {"chemin": "cpp/01-bases.ipynb", "cellule": "01-006", "source": "✍️ **parce que**"})
        self.assertIn("<strong>parce que</strong>", r.json()["html"])
        # Une cellule de cours ne se modifie pas ; une cellule inconnue non plus.
        self.assertEqual(self.api("wiki:atelier_cellule", {"chemin": "cpp/01-bases.ipynb", "cellule": "01-004",
                                                           "source": "x"}).status_code, 404)
        self.assertEqual(self.api("wiki:atelier_cellule", {"chemin": "cpp/01-bases.ipynb", "cellule": "zz",
                                                           "source": "x"}).status_code, 404)
        d = self.donnees(self.client.get("/cahier/cpp/01-bases.ipynb"))
        cellules = {c["id"]: c for e in d["etapes"] for c in e["cellules"]}
        self.assertEqual(cellules["01-005"]["source"], "int main(){}")
        self.assertTrue(cellules["01-005"]["modifie"])
        self.assertIn("parce que", cellules["01-006"]["html"])
        # Un autre compte voit le notebook d'origine.
        autre = get_user_model().objects.create_user("autre", password="x")
        self.client.force_login(autre)
        d = self.donnees(self.client.get("/cahier/cpp/01-bases.ipynb"))
        cellules = {c["id"]: c for e in d["etapes"] for c in e["cellules"]}
        self.assertIn("À toi de jouer", cellules["01-005"]["source"])
        self.client.force_login(self.reader)
        # Revenir au notebook.
        r = self.api("wiki:atelier_cellule", {"chemin": "cpp/01-bases.ipynb", "cellule": "01-005", "reinitialiser": True})
        self.assertIn("À toi de jouer", r.json()["cellule"]["source"])
        self.assertFalse(ReponseCellule.objects.filter(cellule="01-005").exists())

    def test_telecharger_avec_mes_reponses(self):
        ReponseCellule.objects.create(player="lecteur", cahier="cpp/01-bases.ipynb", cellule="01-005", source="// moi\n",
                                      sorties=[{"t": "stdout", "x": "42\n"}])
        r = self.client.get(reverse("wiki:cahier_telecharger", args=["cpp/01-bases.ipynb"]))
        self.assertIn("attachment", r["Content-Disposition"])
        nb = json.loads(r.content)
        c = next(c for c in nb["cells"] if c.get("id") == "01-005")
        self.assertEqual(c["source"], "// moi\n")
        self.assertEqual(c["outputs"], [{"output_type": "stream", "name": "stdout", "text": "42\n"}])
        self.assertEqual(len(nb["cells"]), len(TUTO))

    def test_noter_un_exercice(self):
        r = self.api("wiki:atelier_noter", {"chemin": "cpp/01-bases.ipynb", "exercice": "1.2", "reussi": True})
        self.assertEqual(r.json(), {"etat": "réussi"})
        r = self.api("wiki:atelier_noter", {"chemin": "cpp/01-bases.ipynb", "exercice": "1.2", "reussi": False})
        self.assertEqual(r.json(), {"etat": "à revoir"})
        self.assertEqual(self.api("wiki:atelier_noter", {"chemin": "cpp/01-bases.ipynb", "exercice": "7.7",
                                                         "reussi": True}).status_code, 404)

    def test_executer_reserve_aux_comptes_autorises(self):
        corps = {"chemin": "cpp/01-bases.ipynb", "cellule": "01-002", "source": "int main(){}"}
        self.assertEqual(self.api("wiki:atelier_executer", corps).status_code, 403)
        self.assertFalse(atelier.peut_executer(self.reader))
        self.reader.user_permissions.add(Permission.objects.get(codename="executer_cpp"))
        self.assertTrue(atelier.peut_executer(get_user_model().objects.get(pk=self.reader.pk)))
        with override_settings(WIKI_CPP_POUR_TOUS=True):
            self.assertTrue(atelier.peut_executer(get_user_model().objects.create_user("x", password="x")))

    def test_droit_donne_sur_la_page_des_utilisateurs(self):
        admin = get_user_model().objects.create_user("chef", password="x", is_staff=True)
        self.client.force_login(admin)
        self.assertContains(self.client.get(reverse("accounts:users")), "Autoriser le C++")
        self.client.post(reverse("accounts:user_action", args=[self.reader.pk]), {"action": "cpp_on"})
        self.assertTrue(get_user_model().objects.get(pk=self.reader.pk).has_perm("wiki.executer_cpp"))
        self.assertContains(self.client.get(reverse("accounts:users")), "Retirer le C++")
        self.client.post(reverse("accounts:user_action", args=[self.reader.pk]), {"action": "cpp_off"})
        self.assertFalse(get_user_model().objects.get(pk=self.reader.pk).has_perm("wiki.executer_cpp"))

    def test_importer_progression_du_tutoriel(self):
        self.write("cpp/progression.json", json.dumps({"1.1": {"etat": "réussi", "essais": 3}, "9.9": {"etat": "réussi"},
                                                       "1.2": {"etat": "inconnu"}}))
        r = self.client.post(reverse("wiki:atelier_importer"), {"dossier": "cpp"})
        self.assertRedirects(r, reverse("wiki:atelier"))
        e = ExerciceAtelier.objects.get(player="lecteur")
        self.assertEqual((e.cahier, e.exercice, e.etat, e.essais), ("cpp/01-bases.ipynb", "1.1", "réussi", 3))

    def test_fichiers_crees_proteges(self):
        vault = get_vault()
        self.write("cpp/outil.hpp", "inline int f() { return 1; }\n")
        c = cahiers.charger(vault, "cpp/01-bases.ipynb")
        espace, cwd = atelier.preparer_espace(self.reader, c, vault)
        (cwd / "resultat.txt").write_text("42", encoding="utf-8")
        secret = Path(self.tmp.name) / "secret.txt"
        secret.write_text("secret", encoding="utf-8")
        os.symlink(secret, cwd / "lien.txt")
        (cwd / "sous").mkdir()
        os.symlink(Path(self.tmp.name), cwd / "sous" / "dossier")
        os.link(secret, cwd / "dur.txt")  # lien physique vers un fichier du serveur
        # Un nom qui n'est pas de l'UTF-8 (écrit par un programme) ne casse pas la page.
        open(os.path.join(os.fsencode(cwd), b"r\xe9sultat.txt"), "wb").close()
        self.assertEqual(atelier.fichiers_crees(self.reader, c), [("dur.txt", 6), ("resultat.txt", 2)])
        self.assertEqual(self.client.get("/cahier/cpp/01-bases.ipynb").status_code, 200)
        url = reverse("wiki:atelier_fichiers", args=["cpp/01-bases.ipynb"])
        r = self.client.get(url, {"f": "resultat.txt"})
        self.assertEqual(b"".join(r.streaming_content), b"42")
        self.assertIn("attachment", r["Content-Disposition"])
        for refuse in ("lien.txt", "dur.txt", "sous/dossier/secret.txt", "../" * 6 + "etc/passwd", "sous", "",
                       "/etc/passwd"):
            self.assertEqual(self.client.get(url, {"f": refuse}).status_code, 404, refuse)
        # Sans « f » : la liste, pour la page qui la rafraîchit après une exécution.
        liste = self.client.get(url).json()["fichiers"]
        self.assertEqual([f["nom"] for f in liste], ["dur.txt", "resultat.txt"])
        # Pendant qu'un programme du compte tourne : ni téléchargement ni vidage.
        ex = atelier.Execution(self.reader, c, "01-002", "", False)
        atelier._executions[ex.id] = ex
        self.addCleanup(atelier._executions.pop, ex.id, None)
        self.assertEqual(self.client.get(url, {"f": "resultat.txt"}).status_code, 409)
        self.client.post(reverse("wiki:atelier_vider", args=["cpp/01-bases.ipynb"]))
        self.assertTrue((cwd / "resultat.txt").exists())
        ex.termine.set()
        self.assertEqual(self.client.get(url, {"f": "resultat.txt"}).status_code, 200)
        # Les éléments du dossier du notebook sont visibles depuis l'espace (../outil.hpp...),
        # mais pas les corrigés ni la progression.
        self.assertTrue((espace / "outil.hpp").is_symlink())
        self.assertFalse((espace / "corriges.json").exists())
        # L'espace reste au serveur (le programme n'y écrit pas, seulement dans fichiers_crees).
        self.assertEqual(espace.stat().st_uid, os.geteuid())
        (espace / "laisse.bin").write_bytes(b"x")  # écrit par une ancienne version
        atelier.preparer_espace(self.reader, c, vault)
        self.assertFalse((espace / "laisse.bin").exists())
        # fichiers_crees remplacé par un lien : refait en vrai dossier.
        import shutil
        shutil.rmtree(cwd)
        os.symlink(self.tmp.name, cwd)
        self.assertEqual(atelier.fichiers_crees(self.reader, c), [])
        _, cwd = atelier.preparer_espace(self.reader, c, vault)
        self.assertFalse(cwd.is_symlink())
        r = self.client.post(reverse("wiki:atelier_vider", args=["cpp/01-bases.ipynb"]), {"etape": "01-004"})
        self.assertRedirects(r, "/cahier/cpp/01-bases.ipynb#01-004", fetch_redirect_response=False)
        self.assertFalse(cwd.exists())

    def test_reponse_redigee_limitee(self):
        corps = {"chemin": "cpp/01-bases.ipynb", "cellule": "01-006"}
        trop = self.api("wiki:atelier_cellule", {**corps, "source": "x" * (cahiers.REPONSE_MAX + 1)})
        self.assertEqual(trop.status_code, 400)
        # Une longue suite de [ (très lente pour Python-Markdown) est affichée telle quelle, vite.
        debut = time.monotonic()
        r = self.api("wiki:atelier_cellule", {**corps, "source": "[" * cahiers.REPONSE_MAX})
        self.assertEqual(r.status_code, 200)
        self.assertIn("[[[[", r.json()["html"])
        self.assertEqual(self.client.get("/cahier/cpp/01-bases.ipynb").status_code, 200)
        self.assertLess(time.monotonic() - debut, 5)
        # Le code d'une cellule peut être plus long qu'une réponse rédigée.
        r = self.api("wiki:atelier_cellule", {**corps, "cellule": "01-005", "source": "x" * (cahiers.REPONSE_MAX + 1)})
        self.assertEqual(r.status_code, 200)

    def test_pages_jamais_en_cache(self):
        for url in ("/cahier/cpp/01-bases.ipynb", reverse("wiki:atelier")):
            self.assertIn("no-cache", self.client.get(url)["Cache-Control"], url)

    def test_execution_bornee_en_memoire(self):
        c = cahiers.charger(get_vault(), "cpp/01-bases.ipynb")
        ex = atelier.Execution(self.reader, c, "01-002", "", False)
        ex.ecrire("stdout", "a" * (atelier.TEXTE_MEMOIRE_MAX - 10))
        ex.ecrire("stdout", "b" * 100)
        ex.ecrire("stdout", "c" * 100)
        texte = "".join(e["x"] for e in ex.evenements)
        self.assertEqual(texte.count("b"), 10)
        self.assertNotIn("c", texte.replace("coupée", ""))
        self.assertEqual(texte.count("suite de la sortie coupée"), 1)
        image = {"t": "image", "mime": "image/png", "data": "A" * (atelier.IMAGES_MEMOIRE_MAX // 2 + 1), "nom": "i.png"}
        for _ in range(3):
            ex.ajouter(dict(image))
        self.assertEqual(sum(e["t"] == "image" for e in ex.evenements), 1)
        # Saisies : bornées, et refusées quand le programme lit celles du corrigé.
        self.assertTrue(all(ex.saisir("1") for _ in range(atelier.SAISIES_MAX)))
        self.assertFalse(ex.saisir("1"))
        ex.interactif = False
        ex.saisies = __import__("queue").Queue()
        self.assertFalse(ex.saisir("1"))

    def test_sortie_gardee_sans_ecraser_un_code_plus_recent(self):
        c = cahiers.charger(get_vault(), "cpp/01-bases.ipynb")
        cle = {"player": "lecteur", "cahier": c.chemin, "cellule": "01-002"}
        # Code enregistré avant le lancement : remplacé par celui qui a tourné.
        ReponseCellule.objects.create(**cle, source="ancien")
        ex = atelier.Execution(self.reader, c, "01-002", "lance", False)
        ex.ecrire("stdout", "1\n")
        atelier._garder(ex)
        r = ReponseCellule.objects.get(**cle)
        self.assertEqual((r.source, r.sorties), ("lance", [{"t": "stdout", "x": "1\n"}]))
        # Code modifié (et enregistré par la page) pendant l'exécution : gardé, seule la sortie change.
        ex = atelier.Execution(self.reader, c, "01-002", "lance", False)
        ReponseCellule.objects.filter(**cle).update(source="tape pendant")
        r = ReponseCellule.objects.get(**cle)
        r.save(update_fields=["modifie_le"])
        ex.ecrire("stdout", "2\n")
        atelier._garder(ex)
        r = ReponseCellule.objects.get(**cle)
        self.assertEqual((r.source, r.sorties), ("tape pendant", [{"t": "stdout", "x": "2\n"}]))


@unittest.skipUnless(COMPILATEUR, "aucun compilateur C++ sur cette machine")
class ExecutionTests(TransactionTestCase):
    """Vraies compilations et exécutions, comme depuis la page."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.chmod(self.tmp.name, 0o755)  # comme un vrai coffre : lisible par le compte du bac à sable
        self.root = Path(self.tmp.name) / "coffre"
        override = override_settings(WIKI_DIR=self.root, SECURE_SSL_REDIRECT=False,
                                     WIKI_CPP_DOSSIER=Path(self.tmp.name) / "atelier", WIKI_CPP_PRECOMPILE=False)
        override.enable()
        self.addCleanup(override.disable)
        atelier.reinitialiser()
        self.addCleanup(atelier.reinitialiser)
        (self.root / "cpp").mkdir(parents=True)
        (self.root / "cpp/01-bases.ipynb").write_text(notebook(TUTO), encoding="utf-8")
        (self.root / "cpp/corriges.json").write_text(json.dumps(CORRIGES), encoding="utf-8")
        (self.root / "cpp/outil.hpp").write_text("inline int triple(int x) { return 3 * x; }\n", encoding="utf-8")
        self.user = get_user_model().objects.create_user("eleve", password="x", is_staff=True)
        self.client.force_login(self.user)

    def lancer(self, source, cellule="01-002", saisies=(), libre=False):
        r = self.client.post(reverse("wiki:atelier_executer"), json.dumps(
            {"chemin": "cpp/01-bases.ipynb", "cellule": cellule, "source": source, "libre": libre}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        ident = r.json()["id"]
        url = reverse("wiki:atelier_execution", args=[ident])
        evenements, n, a_envoyer = [], 0, list(saisies)
        limite = time.monotonic() + 120
        while time.monotonic() < limite:
            d = self.client.get(url, {"depuis": n}).json()
            evenements += d["evenements"]
            n = d["n"]
            if d["fini"]:
                return evenements, d
            if d["attend"] and a_envoyer:
                self.client.post(url + "saisie/", json.dumps({"ligne": a_envoyer.pop(0)}), content_type="application/json")
            time.sleep(0.05)
        self.fail("l'exécution ne s'est pas terminée")

    @staticmethod
    def texte(evenements, *flux):
        return "".join(e.get("x", "") for e in evenements if e["t"] in flux)

    def test_programme_et_sortie_gardee(self):
        evenements, d = self.lancer('#include <iostream>\n#include "outil.hpp"\nint main() { std::cout << triple(14) << "\\n"; }')
        self.assertEqual(self.texte(evenements, "stdout"), "42\n")
        r = ReponseCellule.objects.get(player="eleve", cellule="01-002")
        self.assertEqual(r.sorties, [{"t": "stdout", "x": "42\n"}])

    def test_saisie_au_clavier(self):
        source = ('#include <iostream>\n#include <string>\nint main() { std::string a; std::cout << "Nom ? " << std::flush;'
                  ' std::cin >> a; std::cout << "Salut " << a << "\\n"; }')
        evenements, _ = self.lancer(source, saisies=["Ada"])
        self.assertEqual(self.texte(evenements, "stdout", "stdin"), "Nom ? Ada\nSalut Ada\n")

    def test_fragment_et_erreur_de_compilation(self):
        evenements, _ = self.lancer('std::cout << "frag" << std::endl;')
        self.assertEqual(self.texte(evenements, "stdout"), "frag\n")
        evenements, _ = self.lancer("int main() { int x = 1 }")
        erreur = next(e for e in evenements if e["t"] == "erreur")
        self.assertEqual(erreur["titre"], "Compilation impossible.")
        self.assertIn("point-virgule", erreur["x"])
        evenements, _ = self.lancer("//@ inconnue\nint main() {}")
        self.assertEqual(evenements[-1]["titre"], "Directive")

    def test_verification_et_progression(self):
        evenements, d = self.lancer(DOUBLE, cellule="01-005")
        cartes = " ".join(e.get("html", "") for e in evenements if e["t"] == "carte")
        self.assertIn("Exercice 1.1 réussi", cartes)
        self.assertIn("Saisie de test : 7", self.texte(evenements, "stdout"))
        self.assertEqual(d["etats"], {"1.1": "réussi"})
        e = ExerciceAtelier.objects.get(player="eleve", exercice="1.1")
        self.assertEqual((e.etat, e.essais), ("réussi", 1))
        # Un squelette non rempli ne compte pas comme un échec.
        self.lancer(TUTO[5]["source"], cellule="01-005")
        self.assertEqual(ExerciceAtelier.objects.get(player="eleve", exercice="1.1").essais, 1)
        # « Essayer avec mes saisies » : sans vérification, la saisie vient du clavier.
        evenements, _ = self.lancer(DOUBLE, cellule="01-005", saisies=["5"], libre=True)
        self.assertIn("Le double de 5 est 10", self.texte(evenements, "stdout"))

    def test_directives_de_progression(self):
        evenements, _ = self.lancer("//@ fait 1.2", cellule="01-005")
        self.assertIn("noté <strong>réussi</strong>", evenements[0]["html"])
        self.assertEqual(ExerciceAtelier.objects.get(player="eleve", exercice="1.2").etat, "réussi")
        evenements, _ = self.lancer("//@ fait 8.8", cellule="01-005")
        self.assertEqual(evenements[-1]["titre"], "Directive")

    def test_fichiers_crees_et_images(self):
        import base64
        octets = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4//8/AwAI/AL+p5qgoAAAAABJRU5ErkJggg==")
        source = ('#include <fstream>\nint main() {\n  std::ofstream("note.txt") << "gardé";\n'
                  '  std::ofstream f("point.png", std::ios::binary);\n'
                  f'  const unsigned char d[] = {{{", ".join(str(o) for o in octets)}}};\n'
                  '  f.write(reinterpret_cast<const char*>(d), sizeof d);\n}\n')
        evenements, _ = self.lancer(source)
        image = next((e for e in evenements if e["t"] == "image"), None)
        self.assertIsNotNone(image, evenements)
        self.assertEqual((image["nom"], image["mime"]), ("point.png", "image/png"))
        # Le fichier est gardé d'une exécution à l'autre, dans le dossier du compte.
        evenements, _ = self.lancer('#include <fstream>\n#include <iostream>\nint main() { std::ifstream f("note.txt");'
                                    ' std::string s; f >> s; std::cout << s; }')
        self.assertEqual(self.texte(evenements, "stdout"), "gardé")
        cahier = cahiers.charger(get_vault(), "cpp/01-bases.ipynb")
        self.assertIn("note.txt", [n for n, _ in atelier.fichiers_crees(self.user, cahier)])

    def test_arret_et_execution_d_un_autre_compte(self):
        r = self.client.post(reverse("wiki:atelier_executer"), json.dumps(
            {"chemin": "cpp/01-bases.ipynb", "cellule": "01-002", "source": "int main() { for (;;) {} }"}),
            content_type="application/json")
        url = reverse("wiki:atelier_execution", args=[r.json()["id"]])
        autre = get_user_model().objects.create_user("autre", password="x", is_staff=True)
        self.client.force_login(autre)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url + "arreter/").status_code, 404)
        self.client.force_login(self.user)
        self.client.post(url + "arreter/")
        limite = time.monotonic() + 60
        while not (d := self.client.get(url).json())["fini"] and time.monotonic() < limite:
            time.sleep(0.1)
        self.assertTrue(d["fini"])
        self.assertIn("arrêté", json.dumps(d["evenements"], ensure_ascii=False))

    def attendre_execution(self, url):
        limite = time.monotonic() + 60
        while (d := self.client.get(url).json())["etat"] != "execution" and time.monotonic() < limite:
            time.sleep(0.05)
        self.assertEqual(d["etat"], "execution")
        return d

    def finir(self, url, secondes=30):
        limite = time.monotonic() + secondes
        evenements = []
        while time.monotonic() < limite:
            d = self.client.get(url, {"depuis": len(evenements)}).json()
            evenements += d["evenements"]
            if d["fini"]:
                return evenements, d
            time.sleep(0.1)
        self.fail("l'exécution ne s'est pas arrêtée")

    def demarrer(self, source, cellule="01-002"):
        r = self.client.post(reverse("wiki:atelier_executer"), json.dumps(
            {"chemin": "cpp/01-bases.ipynb", "cellule": cellule, "source": source}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        return reverse("wiki:atelier_execution", args=[r.json()["id"]])

    def test_arret_meme_si_le_programme_ne_lit_pas_ses_saisies(self):
        # Plus de saisies que le tube vers std::cin n'en contient (64 Kio) : rien ne bloque.
        url = self.demarrer("#include <unistd.h>\nint main() { for (;;) pause(); }")
        self.attendre_execution(url)
        for _ in range(10):
            self.client.post(url + "saisie/", json.dumps({"ligne": "a" * 10_000}), content_type="application/json")
        self.client.post(url + "arreter/")
        debut = time.monotonic()
        evenements, _ = self.finir(url)
        self.assertLess(time.monotonic() - debut, 15)
        self.assertIn("arrêté à ta demande", json.dumps(evenements, ensure_ascii=False))

    def test_arret_meme_si_le_programme_ferme_ses_sorties(self):
        url = self.demarrer("#include <unistd.h>\nint main() { close(1); close(2); for (;;) pause(); }")
        self.attendre_execution(url)
        time.sleep(0.5)
        self.client.post(url + "arreter/")
        self.finir(url, 15)

    def test_place_controlee_pendant_l_execution(self):
        source = ('#include <fstream>\n#include <string>\n#include <unistd.h>\nint main() {\n'
                  '  std::string bloc(256 * 1024, \'x\');\n'
                  '  for (int i = 0; i < 400; ++i) { std::ofstream("f" + std::to_string(i)) << bloc; usleep(20000);'
                  ' if (i % 5 == 0) { std::cout << "." << std::flush; } }\n}\n').replace("20000", "50000")
        source = source.replace("#include <fstream>", "#include <fstream>\n#include <iostream>")
        with override_settings(WIKI_CPP_QUOTA=1):
            evenements, _ = self.finir(self.demarrer(source), 60)
        self.assertIn("place permise", json.dumps(evenements, ensure_ascii=False))
        cahier = cahiers.charger(get_vault(), "cpp/01-bases.ipynb")
        self.assertLess(sum(t for _, t in atelier.fichiers_crees(self.user, cahier)), 6 << 20)
        # Dossier plein : le programme suivant ne se lance pas.
        with override_settings(WIKI_CPP_QUOTA=1):
            evenements, _ = self.lancer("int main() {}")
        self.assertEqual(evenements[-1]["titre"], "Dossier plein")

    def test_arret_pendant_la_verification_ne_compte_pas(self):
        url = self.demarrer("//@ verifier 1.1\n#include <iostream>\nint main() { int n; std::cin >> n; for (;;) {} }",
                            cellule="01-005")
        d = self.attendre_execution(url)
        self.assertFalse(d["interactif"])  # les saisies viennent du corrigé
        r = self.client.post(url + "saisie/", json.dumps({"ligne": "1"}), content_type="application/json")
        self.assertEqual(r.status_code, 409)
        self.client.post(url + "arreter/")
        self.finir(url)
        self.assertFalse(ExerciceAtelier.objects.filter(player="eleve", exercice="1.1").exists())

    def test_sortie_proche_sans_note(self):
        source = DOUBLE.replace('"Le double de "', '"Essai 1 : le double de "')
        evenements, d = self.lancer(source, cellule="01-005")
        cartes = " ".join(e.get("html", "") for e in evenements if e["t"] == "carte")
        self.assertIn("À comparer", cartes)
        self.assertNotIn("réussi", cartes)
        self.assertEqual(d["etats"], {})

    def test_deux_executions_du_meme_compte_a_la_suite(self):
        # La seconde attend que la première (arrêtée) ait rendu l'espace de travail.
        premiere = self.demarrer("#include <unistd.h>\nint main() { for (;;) pause(); }")
        self.attendre_execution(premiere)
        evenements, _ = self.lancer('#include <fstream>\n#include <iostream>\nint main() {'
                                    ' std::cout << std::ofstream("ok.txt").good() << "\\n"; }')
        self.assertEqual(self.texte(evenements, "stdout"), "1\n")
        evenements, _ = self.finir(premiere)
        self.assertIn("arrêté", json.dumps(evenements, ensure_ascii=False))

    @unittest.skipUnless(os.geteuid() == 0, "le bac à sable par compte demande un serveur root")
    def test_bac_a_sable_root(self):
        evenements, _ = self.lancer('#include <fstream>\n#include <iostream>\n#include <unistd.h>\nint main() {'
                                    ' std::cout << getuid() << " " << std::ifstream("/etc/shadow").good() << "\\n"; }')
        uid, lisible = self.texte(evenements, "stdout").split()
        self.assertGreaterEqual(int(uid), 61000)
        self.assertEqual(lisible, "0")

    @unittest.skipUnless(os.geteuid() == 0, "le bac à sable par compte demande un serveur root")
    def test_compte_pris_par_un_autre_processus(self):
        # Un autre processus du wiki (second serveur, tests lancés à côté) a pris le premier
        # compte et y fait tourner un programme : le nôtre tourne sous un autre compte, sans
        # arrêter le sien.
        s = atelier.service()
        comptes = range(s.uid_base, s.uid_base + s.places.qsize())
        pris = atelier.prendre_compte(s.verrous, comptes[0], attente=60)
        self.assertIsNotNone(pris)
        autre = None
        try:
            autre = subprocess.Popen(["sleep", "60"], user=comptes[0], group=comptes[0], extra_groups=[],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            evenements, _ = self.lancer('#include <iostream>\n#include <unistd.h>\n'
                                        'int main() { std::cout << getuid() << "\\n"; }')
            self.assertIn(int(self.texte(evenements, "stdout")), comptes[1:])
            self.assertIsNone(autre.poll(), "le programme de l'autre processus a été arrêté")
        finally:
            if autre is not None:
                autre.kill()
                autre.wait()
            atelier.rendre_compte(pris)
        # Ce processus a rendu toutes ses places (une place n'est rendue qu'avec son compte).
        limite = time.monotonic() + 10
        while s.places.qsize() < len(comptes) and time.monotonic() < limite:
            time.sleep(0.05)
        self.assertEqual(s.places.qsize(), len(comptes))
        # Tous les comptes pris ailleurs : le programme attend, puis renonce.
        pris = [atelier.prendre_compte(s.verrous, uid, attente=60) for uid in comptes]
        try:
            self.assertNotIn(None, pris)
            with mock.patch.object(atelier, "ATTENTE_PLACE", 1):
                evenements, _ = self.lancer("int main() {}")
            self.assertEqual(evenements[-1]["titre"], "Serveur occupé")
        finally:
            for fd in pris:
                atelier.rendre_compte(fd)

    @unittest.skipUnless(os.geteuid() == 0, "le bac à sable par compte demande un serveur root")
    def test_attente_signalee_aux_autres_processus(self):
        # Tous les comptes pris ailleurs : le programme signale qu'il attend (les autres
        # processus lui cèdent la place), puis retire ce signal une fois sa place obtenue.
        s = atelier.service()
        comptes = range(s.uid_base, s.uid_base + s.places.qsize())
        signaux = [s.verrous / f"{uid}.attente.{os.getpid()}" for uid in comptes]
        pris = [atelier.prendre_compte(s.verrous, uid, attente=60) for uid in comptes]
        try:
            self.assertNotIn(None, pris)
            url = self.demarrer('#include <iostream>\nint main() { std::cout << "ok\\n"; }')
            limite = time.monotonic() + 10
            while not any(f.exists() and VerrousTests.verrouille(f) for f in signaux) and time.monotonic() < limite:
                time.sleep(0.05)
            self.assertTrue(any(f.exists() and VerrousTests.verrouille(f) for f in signaux), "attente non signalée")
        finally:
            for fd in pris:
                atelier.rendre_compte(fd)
        evenements, _ = self.finir(url, secondes=60)
        self.assertEqual(self.texte(evenements, "stdout"), "ok\n")
        self.assertFalse(any(f.exists() for f in signaux), "signal d'attente jamais retiré")

    @unittest.skipUnless(os.geteuid() == 0, "le bac à sable par compte demande un serveur root")
    def test_essai_de_bubblewrap_remis_au_premier_programme(self):
        # Au démarrage, tous les comptes sont pris par un autre processus : bubblewrap n'est
        # pas essayé (jamais sans compte pris). Le premier programme l'essaie sous son compte ;
        # un second, arrivé pendant l'essai, attend son résultat et passe lui aussi par bwrap.
        # Des comptes à ce test (selon le pid) : les autres processus de tests lancés à côté
        # ne les prennent pas pendant qu'il attend ses deux places.
        base = 62000 + os.getpid() % 400 * 2
        reglages = override_settings(WIKI_CPP_UID=base, WIKI_CPP_SIMULTANES=2)
        reglages.enable()
        self.addCleanup(reglages.disable)
        verrous = atelier.dossier_verrous()
        comptes = range(base, base + 2)
        essais, vus, relache = [], [], threading.Event()
        vrai_which = atelier.shutil.which

        def essai(chemin, uid=None, gid=None):
            essais.append((uid, atelier.prendre_compte(verrous, uid) is None))
            relache.wait(120)
            return True

        def compiler_executer(ex, vault, at, *args):
            vus.append((at.bac.uid, at.bac.bwrap))

        pris = [atelier.prendre_compte(verrous, uid, attente=60) for uid in comptes]
        try:
            self.assertNotIn(None, pris)
            with mock.patch.object(atelier.shutil, "which",
                                   lambda nom, *a, **k: "/faux/bwrap" if nom == "bwrap" else vrai_which(nom, *a, **k)), \
                    mock.patch.object(atelier, "traversable_par_tous", return_value=True), \
                    mock.patch.object(atelier, "_essayer_bwrap", functools.partial(atelier._essayer_bwrap, attente=0.3)), \
                    mock.patch.object(atelier_moteur, "bwrap_fonctionne", essai), \
                    mock.patch.object(atelier, "_compiler_executer", compiler_executer), \
                    mock.patch.object(atelier, "_garder"):
                s = atelier.service()
                self.assertEqual((s.atelier.bac.bwrap, s.bwrap_a_essayer, essais), (None, "/faux/bwrap", []))
                autre = get_user_model().objects.create_user("eleve2", password="x", is_staff=True)
                client2 = Client()
                client2.force_login(autre)
                urls = [self.demarrer("int main() {}")]
                r = client2.post(reverse("wiki:atelier_executer"), json.dumps(
                    {"chemin": "cpp/01-bases.ipynb", "cellule": "01-002", "source": "int main() {}"}),
                    content_type="application/json")
                self.assertEqual(r.status_code, 200, r.content)
                urls.append(reverse("wiki:atelier_execution", args=[r.json()["id"]]))
                for fd in pris:
                    atelier.rendre_compte(fd)
                pris = []
                # L'essai a commencé et les deux programmes ont leur place : le second ne part pas avant la fin de l'essai.
                limite = time.monotonic() + 60
                while not (essais and s.places.qsize() == 0) and time.monotonic() < limite:
                    time.sleep(0.02)
                self.assertTrue(essais and s.places.qsize() == 0, (essais, s.places.qsize()))
                time.sleep(0.3)
                self.assertEqual(vus, [], "un programme est parti pendant l'essai de bubblewrap")
                relache.set()
                for client, url in ((self.client, urls[0]), (client2, urls[1])):
                    limite = time.monotonic() + 60
                    while not client.get(url).json()["fini"] and time.monotonic() < limite:
                        time.sleep(0.05)
        finally:
            relache.set()
            for fd in pris:
                atelier.rendre_compte(fd)
        self.assertEqual(len(essais), 1, essais)
        self.assertTrue(essais[0][1], "essai sans compte pris")
        self.assertEqual(sorted(b for _, b in vus), ["/faux/bwrap", "/faux/bwrap"], vus)
        self.assertEqual(s.bwrap_a_essayer, None)

    @unittest.skipUnless(os.geteuid() == 0, "le bac à sable par compte demande un serveur root")
    def test_compte_nettoye_seulement_sous_son_verrou(self):
        # Un compte n'est nettoyé (processus arrêtés, fichiers temporaires effacés) que pris
        # par ce processus : jamais celui qu'un autre processus vient de reprendre.
        s = atelier.service()
        libres = []

        def sous_verrou(vrai):
            def appel(uid, *args, **kwargs):
                fd = atelier.prendre_compte(s.verrous, uid)
                if fd is not None:
                    libres.append((vrai.__name__, uid))
                    atelier.rendre_compte(fd)
                return vrai(uid, *args, **kwargs)
            return appel

        with mock.patch.object(atelier_moteur, "nettoyer_compte", sous_verrou(atelier_moteur.nettoyer_compte)), \
                mock.patch.object(atelier_moteur, "nettoyer_temporaires", sous_verrou(atelier_moteur.nettoyer_temporaires)):
            evenements, _ = self.lancer('#include <iostream>\nint main() { std::cout << "ok\\n"; }')
            self.assertEqual(self.texte(evenements, "stdout"), "ok\n")
            url = self.demarrer("#include <unistd.h>\nint main() { for (;;) pause(); }")
            self.attendre_execution(url)
            self.client.post(url + "arreter/")
            self.finir(url)
        self.assertEqual(libres, [])


class VerrousTests(unittest.TestCase):
    """Verrous des comptes du bac à sable, communs aux processus du wiki de la machine."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dossier = Path(self.tmp.name)

    def test_un_compte_a_la_fois(self):
        fd = atelier.prendre_compte(self.dossier, 61000)
        self.assertIsNotNone(fd)
        # Un autre descripteur (comme un autre processus) ne peut pas le prendre.
        debut = time.monotonic()
        self.assertIsNone(atelier.prendre_compte(self.dossier, 61000, attente=0.3))
        self.assertGreaterEqual(time.monotonic() - debut, 0.3)
        self.assertIsNotNone(autre := atelier.prendre_compte(self.dossier, 61001))
        atelier.rendre_compte(autre)
        atelier.rendre_compte(fd)
        fd = atelier.prendre_compte(self.dossier, 61000)
        self.assertIsNotNone(fd)
        atelier.rendre_compte(fd)
        atelier.rendre_compte(None)

    def test_dossier_sur(self):
        # Un lien (ou un dossier d'un autre compte) n'est pas pris : dossier suivant.
        cible = self.dossier / "cible"
        cible.mkdir()
        lien = self.dossier / "lien"
        lien.symlink_to(cible)
        suivant = self.dossier / "verrous"
        with mock.patch.object(atelier, "VERROUS", (lien, suivant)):
            self.assertEqual(atelier.dossier_verrous(), suivant)
        self.assertEqual(stat.S_IMODE(suivant.stat().st_mode), 0o700)
        with mock.patch.object(atelier, "VERROUS", (lien,)), self.assertRaises(OSError):
            atelier.dossier_verrous()

    def test_message_sans_dossier_sur(self):
        autre = self.dossier / "fichier"
        autre.write_text("x")
        with mock.patch.object(atelier, "VERROUS", (autre / "sous", self.dossier / "lien")):
            (self.dossier / "lien").symlink_to(self.dossier)
            with self.assertRaises(OSError) as e:
                atelier.dossier_verrous()
        message = str(e.exception)
        self.assertIn(str(autre / "sous"), message)
        self.assertIn("n'est pas un dossier", message)

    def test_place_cedee_a_un_autre_processus_qui_attend(self):
        import queue as files
        s = atelier.Service(verrous=self.dossier, uid_base=61000, places=files.Queue())
        # Personne n'attend : la place resert tout de suite.
        atelier._rendre(s, 0, 61000, atelier.prendre_compte(self.dossier, 61000))
        self.assertEqual(s.places.get_nowait(), 0)
        # Seul un programme de ce processus attend : la place resert tout de suite aussi.
        atelier.attendre_compte(self.dossier, 61000)
        atelier.attendre_compte(self.dossier, 61000)
        self.assertFalse(atelier.quelqu_un_attend(self.dossier, 61000))
        atelier._rendre(s, 0, 61000, atelier.prendre_compte(self.dossier, 61000))
        self.assertEqual(s.places.get_nowait(), 0)
        # Les autres processus voient l'attente tant qu'un programme d'ici attend.
        signal = self.dossier / f"61000.attente.{os.getpid()}"
        atelier.fin_attente(self.dossier, 61000)
        self.assertTrue(self.verrouille(signal))
        atelier.fin_attente(self.dossier, 61000)
        self.assertFalse(signal.exists())
        # Un programme d'un autre processus attend le compte : il a le temps de le prendre.
        autre = self.dossier / "61000.attente.1"
        attente = os.open(autre, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(attente, fcntl.LOCK_SH)
        self.assertTrue(atelier.quelqu_un_attend(self.dossier, 61000))
        atelier._rendre(s, 0, 61000, atelier.prendre_compte(self.dossier, 61000))
        self.assertTrue(s.places.empty())
        fd = atelier.prendre_compte(self.dossier, 61000)
        self.assertIsNotNone(fd)  # l'autre processus le prend
        os.close(attente)
        self.assertFalse(atelier.quelqu_un_attend(self.dossier, 61000))  # fichier resté, mais plus verrouillé
        self.assertEqual(s.places.get(timeout=atelier.CEDER + 2), 0)
        atelier.rendre_compte(fd)

    @staticmethod
    def verrouille(chemin):
        fd = os.open(chemin, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def test_essai_de_bubblewrap_toujours_sous_un_compte_pris(self):
        vus = []

        def essai(chemin, uid=None, gid=None):
            vus.append((uid, atelier.prendre_compte(self.dossier, uid) is None))
            return True

        with mock.patch.object(atelier_moteur, "bwrap_fonctionne", essai), \
                mock.patch.object(atelier_moteur, "nettoyer_compte", return_value=True), \
                override_settings(WIKI_CPP_SIMULTANES=2):
            pris = [atelier.prendre_compte(self.dossier, uid) for uid in (61000, 61001)]
            # Tous les comptes pris ailleurs : pas d'essai (ni sans compte), il est remis.
            self.assertIsNone(atelier._essayer_bwrap("/bin/bwrap", self.dossier, 61000, attente=0.3))
            self.assertEqual(vus, [])
            atelier.rendre_compte(pris[1])
            self.assertTrue(atelier._essayer_bwrap("/bin/bwrap", self.dossier, 61000))
            self.assertEqual(vus, [(61001, True)])
            # Essai remis au premier programme, sous le compte qu'il a pris ; il échoue alors
            # que bubblewrap est exigé : les administrateurs sont prévenus.
            s = atelier.Service(atelier=atelier_moteur.Atelier(compilateur=None), bwrap_a_essayer="/bin/bwrap",
                                bwrap_exige=True)
            with mock.patch.object(atelier_moteur, "bwrap_fonctionne", return_value=False):
                atelier._essai_differe(s, 61001)
            self.assertIsNone(s.atelier.bac.bwrap)
            self.assertIn("WIKI_CPP_BWRAP=1", s.avertissement)
            s = atelier.Service(atelier=atelier_moteur.Atelier(compilateur=None), bwrap_a_essayer="/bin/bwrap")
            programme = atelier.prendre_compte(self.dossier, 61001)
            atelier._essai_differe(s, 61001)
            atelier._essai_differe(s, 61001)  # une seule fois
            self.assertEqual(vus[1:], [(61001, True)])
            self.assertEqual((s.atelier.bac.bwrap, s.bwrap_a_essayer), ("/bin/bwrap", None))
            atelier.rendre_compte(programme)
            atelier.rendre_compte(pris[0])
