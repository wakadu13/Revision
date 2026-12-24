"use strict";
// Atelier C++ : page d'un notebook (/cahier/<chemin>) et parcours (/atelier/).
//
// Le notebook est découpé en étapes (une leçon ou un exercice par écran, #<étape> dans
// l'adresse). Les cellules de code s'écrivent dans CodeMirror ; « ▶ Exécuter » envoie le
// code au serveur (wiki/atelier.py), qui compile et lance le programme, puis la page
// demande la suite de la sortie toutes les fractions de seconde. Ce qu'on tape dans la
// ligne « std::cin » part vers le programme pendant qu'il tourne.
(function () {
  const DERNIER = "atelier-dernier";

  /** el("div.classe", {attributs}, ...enfants) */
  function el(nom, attributs = {}, ...enfants) {
    const [balise, ...classes] = nom.split(".");
    const e = document.createElement(balise);
    if (classes.length) e.className = classes.join(" ");
    for (const [k, v] of Object.entries(attributs)) {
      if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (v !== null && v !== undefined && v !== false) e.setAttribute(k, v === true ? "" : v);
    }
    e.append(...enfants.flat(Infinity).filter((x) => x !== null && x !== undefined && x !== false));
    return e;
  }

  // ---------- Parcours : « Reprendre » ----------

  const reprendre = document.querySelector("[data-atelier-reprendre]");
  if (reprendre) {
    try {
      const d = JSON.parse(localStorage.getItem(DERNIER));
      if (d && typeof d.lien === "string" && d.lien.startsWith("/cahier/")) {
        reprendre.href = d.lien;
        reprendre.querySelector("[data-titre]").textContent = d.titre || "";
        reprendre.hidden = false;
      }
    } catch { /* rien à reprendre */ }
  }

  const donnees = document.getElementById("cahier-donnees");
  if (!donnees) return;
  const D = JSON.parse(donnees.textContent);
  const zone = document.querySelector("[data-cahier-etape]");
  const plan = document.querySelector("[data-cahier-plan]");
  const csrf = document.querySelector("[data-cahier] [name=csrfmiddlewaretoken]").value;
  const CM = window.CM;
  if (!CM) {
    zone.replaceChildren(el("p", {}, "L'éditeur de code n'a pas pu être chargé : recharge la page."));
    return;
  }

  let minuterieAvis;
  function avertir(message) {
    const avis = document.querySelector("[data-cahier-avis]");
    avis.textContent = message;
    avis.hidden = false;
    clearTimeout(minuterieAvis);
    minuterieAvis = setTimeout(() => (avis.hidden = true), 8000);
  }

  async function api(url, corps, options = {}) {
    let r;
    try {
      r = await fetch(url, {
        method: corps === undefined ? "GET" : "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf, Accept: "application/json" },
        body: corps === undefined ? undefined : JSON.stringify(corps),
        credentials: "same-origin",
        ...options,
      });
    } catch {
      throw new Error("Le serveur ne répond pas : vérifie ta connexion.");
    }
    if (!(r.headers.get("Content-Type") || "").includes("json")) {
      throw new Error(r.redirected ? "Ta session a expiré : recharge la page pour te reconnecter." : `Erreur ${r.status}`);
    }
    const reponse = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(reponse.error || `Erreur ${r.status}`);
    return reponse;
  }

  const attendre = (ms) => new Promise((ok) => setTimeout(ok, ms));
  /** decodeURIComponent qui ne lève pas d'erreur (un « % » seul dans l'adresse). */
  const decoder = (t) => { try { return decodeURIComponent(t); } catch { return t; } };
  const sansCouleurs = (t) => String(t || "").replace(/\x1b\[[0-9;]*[A-Za-z]/g, "");
  const etatCase = { "réussi": ["ok", "✓", "réussi"], "à revoir": ["revoir", "↻", "à revoir"] };
  const infosEtat = (etat) => etatCase[etat] || ["", "", "pas encore fait"];
  const caseEtat = (etat) => {
    const [classe, signe, mot] = infosEtat(etat);
    return el("span.atelier-case" + (classe && "." + classe), { title: mot, "aria-label": mot }, signe);
  };

  /** HTML déjà nettoyé par le serveur : liens, formules, coloration. */
  function inserer(boite, html) {
    boite.innerHTML = html;
    for (const a of boite.querySelectorAll("a[href]")) {
      if (/^https?:/.test(a.getAttribute("href"))) { a.target = "_blank"; a.rel = "noopener"; }
    }
    if (window.wikiEnhance) window.wikiEnhance(boite);
  }

  // ---------- Sorties d'une cellule ----------

  const TEXTE_MAX = 200000;

  class Sorties {
    constructor(initiales) {
      this.boite = el("div.atelier-sorties", { "aria-live": "polite" });
      this.vider();
      for (const e of initiales || []) this.ajouter(e);
    }

    vider() {
      this.boite.replaceChildren();
      this.bloc = null;
      this.taille = 0;
      this.boite.hidden = true;
    }

    ajouter(e) {
      this.boite.hidden = false;
      if (e.t === "stdout" || e.t === "stdin" || e.t === "stderr") {
        // Comme dans un terminal : la saisie (écho) s'affiche au milieu de la sortie.
        const flux = e.t === "stderr" ? "stderr" : "stdout";
        if (this.taille > TEXTE_MAX) return;
        if (!this.bloc || this.bloc.dataset.flux !== flux) {
          this.bloc = el("pre.atelier-flux" + (flux === "stderr" ? ".stderr" : ""), { "data-flux": flux });
          this.boite.append(this.bloc);
        }
        let texte = sansCouleurs(e.x);
        if (this.taille + texte.length > TEXTE_MAX) texte = texte.slice(0, TEXTE_MAX - this.taille) + "\n… (suite coupée)";
        this.taille += texte.length;
        this.bloc.append(e.t === "stdin" ? el("span.atelier-echo", {}, texte) : texte);
        return;
      }
      this.bloc = null;
      if (e.t === "erreur") {
        this.boite.append(el("div.atelier-erreur", {}, el("strong", {}, e.titre || "Erreur"), e.x ? el("pre", {}, sansCouleurs(e.x)) : null));
      } else if (e.t === "carte" || e.t === "html") {
        const carte = el("div.atelier-carte.markdown");
        inserer(carte, e.html || "");
        this.boite.append(carte);
      } else if (e.t === "image") {
        const image = el("img", { src: `data:${e.mime};base64,${e.data}`, alt: e.nom || "Image écrite par le programme" });
        this.boite.append(el("figure.atelier-image", {}, image, e.nom ? el("figcaption", {}, e.nom) : null));
      }
    }

    /** Lignes de cellule.cpp signalées par le compilateur. */
    lignesErreur() {
      const lignes = new Set();
      for (const pre of this.boite.querySelectorAll("pre.stderr")) {
        for (const m of pre.textContent.matchAll(/^cellule\.cpp:(\d+):\d+: (?:fatal )?error/gm)) lignes.add(Number(m[1]));
      }
      return [...lignes];
    }
  }

  // ---------- Éditeur ----------

  const style = CM.HighlightStyle.define([
    { tag: [CM.tags.keyword, CM.tags.operatorKeyword, CM.tags.modifier, CM.tags.controlKeyword, CM.tags.definitionKeyword], class: "cmt-keyword" },
    { tag: [CM.tags.string, CM.tags.special(CM.tags.string), CM.tags.character], class: "cmt-string" },
    { tag: [CM.tags.comment, CM.tags.lineComment, CM.tags.blockComment], class: "cmt-code-comment" },
    { tag: [CM.tags.number, CM.tags.bool, CM.tags.null, CM.tags.atom], class: "cmt-number" },
    { tag: [CM.tags.function(CM.tags.variableName), CM.tags.macroName, CM.tags.meta], class: "cmt-function" },
    { tag: [CM.tags.typeName, CM.tags.className, CM.tags.namespace], class: "cmt-type" },
    { tag: [CM.tags.propertyName, CM.tags.special(CM.tags.variableName)], class: "cmt-property" },
  ]);

  // Lignes en erreur, effacées à la première modification.
  const marquer = CM.StateEffect.define();
  const ligneErreur = CM.Decoration.line({ class: "atelier-ligne-erreur" });
  const erreurs = CM.StateField.define({
    create: () => CM.Decoration.none,
    update(valeur, tr) {
      if (tr.docChanged) return CM.Decoration.none;
      for (const e of tr.effects) {
        if (!e.is(marquer)) continue;
        const doc = tr.state.doc;
        valeur = CM.Decoration.set(e.value.filter((n) => n >= 1 && n <= doc.lines).sort((a, b) => a - b)
          .map((n) => ligneErreur.range(doc.line(n).from)));
      }
      return valeur;
    },
    provide: (f) => CM.EditorView.decorations.from(f),
  });

  // Thème clair ou sombre, suivi en direct (bouton du thème, réglage du système).
  const theme = new CM.Compartment();
  const sombre = () => (window.wikiTheme ? window.wikiTheme.resolved() : (document.documentElement.dataset.theme || "light")) === "dark";
  const apparence = CM.EditorView.theme({
    ".cm-content": { caretColor: "var(--accent)" },
    ".cm-cursor, .cm-dropCursor": { borderLeftColor: "var(--accent)", borderLeftWidth: "2px" },
  });
  window.addEventListener("wiki:theme", () => {
    for (const p of programmes) p.vue.dispatch({ effects: theme.reconfigure(CM.EditorView.darkTheme.of(sombre())) });
  });

  function langage() {
    const nom = D.mode === "lecture" ? (D.langage || "python") : "cpp";
    const l = CM.codeLanguage(nom) || CM.codeLanguage("cpp");
    return l ? l.extension : [];
  }

  // ---------- Cellules de code ----------

  const programmes = new Set();

  class Programme {
    constructor(etape, c) {
      this.etape = etape;
      this.c = c;
      this.sorties = new Sorties(c.sorties);
      this.etat = el("span.atelier-etat", { role: "status" });
      const bouton = (texte, agir, classe = "") => el("button.button.small" + classe, { type: "button", onclick: agir }, texte);
      this.principal = bouton("", () => this.executer(), ".primary");
      this.libre = bouton("▶ Essayer avec mes saisies", () => this.executer({ libre: true }));
      this.stop = bouton("■ Arrêter", () => this.arreter(), ".danger");
      this.origine = bouton("↺ Revenir au notebook", () => this.reinitialiser());
      this.origine.title = "Remettre le code et les sorties du notebook (ton code sera perdu)";
      this.stop.hidden = true;
      this.origine.hidden = !c.modifie;

      // Saisie au clavier pendant l'exécution (std::cin).
      this.champ = el("input", { type: "text", autocomplete: "off", spellcheck: "false", "aria-label": "Ligne envoyée au programme (std::cin)" });
      this.champ.addEventListener("keydown", (e) => {
        if (e.key === "d" && e.ctrlKey) { e.preventDefault(); this.finSaisie(); }
      });
      this.saisie = el("form.atelier-saisie", { hidden: true, onsubmit: (e) => { e.preventDefault(); this.envoyer(this.champ.value); } },
        el("label", {}, el("span", {}, "std::cin ←"), this.champ),
        el("button.button.small.primary", { type: "submit" }, "Envoyer ⏎"),
        bouton("Fin de saisie (Ctrl+D)", () => this.finSaisie()));

      const executable = D.executable;
      const editeur = el("div.atelier-code");
      this.vue = new CM.EditorView({
        parent: editeur,
        state: CM.EditorState.create({
          doc: c.source,
          extensions: [
            CM.lineNumbers(), CM.highlightActiveLineGutter(), CM.history(), CM.drawSelection(),
            CM.bracketMatching(), CM.closeBrackets(), CM.indentOnInput(), CM.indentUnit.of("    "),
            CM.syntaxHighlighting(style), langage(), erreurs, apparence, theme.of(CM.EditorView.darkTheme.of(sombre())),
            CM.EditorView.contentAttributes.of({ "aria-label": "Code de la cellule" }),
            CM.EditorState.readOnly.of(D.mode === "lecture"),
            CM.keymap.of([
              { key: "Shift-Enter", run: () => { this.executer(); return true; } },
              { key: "Mod-Enter", run: () => { this.executer(); return true; } },
              { key: "Mod-/", run: CM.toggleComment },
              { key: "Escape", run: (v) => { v.contentDOM.blur(); return true; } },
              CM.indentWithTab, ...CM.closeBracketsKeymap, ...CM.historyKeymap, ...CM.defaultKeymap,
            ]),
            CM.EditorView.updateListener.of((u) => { if (u.docChanged) this.modification(); }),
          ],
        }),
      });
      this.nommerBoutons();
      const actions = executable
        ? el("div.atelier-actions", {}, this.principal, this.libre, this.stop, this.origine, this.etat)
        : el("div.atelier-actions", {}, this.origine, this.etat);
      this.boite = el("div.atelier-programme", {}, editeur, actions, this.saisie, this.sorties.boite);
      programmes.add(this);
    }

    get source() { return this.vue.state.doc.toString(); }

    nommerBoutons() {
      const verifiable = /^\s*\/\/@\s*verifier\s/m.test(this.source);
      this.principal.textContent = verifiable ? "✓ Vérifier" : "▶ Exécuter";
      this.libre.hidden = !verifiable || this.enCours;
    }

    modification() {
      this.modifie = true;
      this.etat.textContent = "";
      this.nommerBoutons();
      clearTimeout(this.minuterie);
      this.minuterie = setTimeout(() => this.enregistrer(), 1200);
    }

    async enregistrer(options) {
      clearTimeout(this.minuterie);
      if (!this.modifie) return;
      this.modifie = false;
      try {
        await api(D.urls.cellule, { chemin: D.chemin, cellule: this.c.id, source: this.source }, options);
        this.origine.hidden = false;
        if (!this.enCours) this.etat.textContent = "Enregistré";
      } catch (e) {
        this.modifie = true;
        this.etat.textContent = "Non enregistré";
        avertir("Non enregistré : " + e.message);
      }
    }

    async reinitialiser() {
      if (this.enCours) return;
      if (!window.confirm("Remettre le code du notebook ? Ce que tu as écrit dans cette cellule sera perdu.")) return;
      try {
        clearTimeout(this.minuterie);
        const { cellule } = await api(D.urls.cellule, { chemin: D.chemin, cellule: this.c.id, reinitialiser: true });
        this.vue.dispatch({ changes: { from: 0, to: this.vue.state.doc.length, insert: cellule.source } });
        clearTimeout(this.minuterie);
        this.modifie = false;
        this.sorties.vider();
        for (const e of cellule.sorties || []) this.sorties.ajouter(e);
        this.origine.hidden = true;
        this.etat.textContent = "Code du notebook remis";
      } catch (e) {
        avertir(e.message);
      }
    }

    occupe(oui) {
      this.enCours = oui;
      this.principal.disabled = oui;
      this.libre.disabled = oui;
      this.origine.disabled = oui;
      this.stop.hidden = !oui;
      this.nommerBoutons();
    }

    async executer({ libre = false } = {}) {
      if (this.enCours || !D.executable) return;
      for (const p of programmes) if (p !== this && p.enCours) p.arreter();
      this.occupe(true);
      clearTimeout(this.minuterie);
      this.modifie = false; // le serveur garde le code avec la sortie
      this.sorties.vider();
      this.vue.dispatch({ effects: marquer.of([]) });
      this.etat.textContent = "Envoi…";
      const debut = performance.now();
      try {
        const { id } = await api(D.urls.executer, { chemin: D.chemin, cellule: this.c.id, source: this.source, libre });
        this.id = id;
        await this.suivre(id);
        const duree = ((performance.now() - debut) / 1000).toFixed(1).replace(".", ",");
        this.etat.textContent = `Terminé en ${duree} s`;
      } catch (e) {
        this.etat.textContent = "Interrompu";
        this.sorties.ajouter({ t: "erreur", titre: "Arrêt", x: e.message });
        // Le serveur n'a peut-être pas reçu (ni gardé) ce code : on l'enregistre à part.
        this.modifie = true;
        this.enregistrer();
      } finally {
        this.id = null;
        this.saisie.hidden = true;
        this.boite.classList.remove("attend");
        this.occupe(false);
        this.origine.hidden = false;
        rafraichirFichiers();
      }
      const lignes = this.sorties.lignesErreur();
      if (lignes.length) this.vue.dispatch({ effects: marquer.of(lignes) });
    }

    async suivre(id) {
      const url = D.urls.execution.replace("ID", encodeURIComponent(id));
      let n = 0;
      let pause = 100;
      let echecs = 0;
      for (;;) {
        let r;
        try {
          r = await api(`${url}?depuis=${n}`);
          echecs = 0;
        } catch (e) {
          if (++echecs >= 6) throw e;
          await attendre(1000);
          continue;
        }
        for (const e of r.evenements) this.sorties.ajouter(e);
        n = r.n;
        // Page quittée sans rechargement (plein écran) : inutile de laisser tourner le programme.
        if (!zone.isConnected && !r.fini && !this.abandonne) {
          this.abandonne = true;
          this.arreter();
        }
        this.montrer(r);
        if (r.fini) {
          if (r.etats) majEtats(r.etats);
          return;
        }
        pause = r.evenements.length ? 100 : Math.min(pause * 1.4, r.attend ? 700 : 400);
        await attendre(pause);
      }
    }

    montrer(r) {
      const mots = { attente: "En attente d'une place…", compilation: "Compilation…", execution: "Exécution…" };
      if (!r.fini) this.etat.textContent = r.attend ? "Le programme attend ta saisie" : (mots[r.etat] || "");
      // Pas de saisie au clavier quand le programme lit les saisies du corrigé (ou de //@ entree).
      const enMarche = r.etat === "execution" && !r.fini && r.interactif !== false;
      this.saisie.hidden = !enMarche;
      if (r.attend && enMarche && !this.boite.classList.contains("attend")) {
        this.boite.classList.add("attend");
        // Le curseur va dans la ligne std::cin, sauf si on écrit ailleurs sur la page.
        const actif = document.activeElement;
        if (!actif || actif === document.body || (this.boite.contains(actif) && !this.vue.hasFocus)) {
          this.champ.focus({ preventScroll: true });
        }
      } else if (!r.attend) {
        this.boite.classList.remove("attend");
      }
    }

    async envoyer(ligne) {
      if (!this.id) return;
      const id = this.id;
      if (ligne !== null) this.champ.value = "";
      try {
        await api(D.urls.execution.replace("ID", encodeURIComponent(id)) + "saisie/", { ligne });
      } catch (e) {
        if (ligne !== null && !this.champ.value) this.champ.value = ligne; // rien n'est perdu
        avertir(e.message);
      }
      if (this.id === id) this.champ.focus({ preventScroll: true });
    }

    /** Ctrl+D : envoie d'abord ce qui est tapé, puis la fin de saisie. */
    async finSaisie() {
      if (this.champ.value) {
        await this.envoyer(this.champ.value);
        if (this.champ.value) return; // la ligne n'est pas partie : pas de fin de saisie non plus
      }
      await this.envoyer(null);
    }

    async arreter() {
      if (!this.id) return;
      try {
        await api(D.urls.execution.replace("ID", encodeURIComponent(this.id)) + "arreter/", {});
      } catch (e) {
        avertir(e.message);
      }
    }

    /** Page quittée : le programme est arrêté (le serveur le ferait de lui-même un peu plus tard). */
    abandonner() {
      if (!this.id || !navigator.sendBeacon) return;
      const corps = new FormData();
      corps.append("csrfmiddlewaretoken", csrf);
      navigator.sendBeacon(D.urls.execution.replace("ID", encodeURIComponent(this.id)) + "arreter/", corps);
    }
  }

  // ---------- Cellules de texte ----------

  const REPONSE_MAX = 20000; // caractères d'une réponse rédigée (cahiers.REPONSE_MAX)
  const brouillons = new Set(); // réponses en cours d'écriture : fonctions qui les enregistrent

  function vueTexte(c) {
    if (!c.reponse) {
      const boite = el("div.atelier-texte.markdown");
      inserer(boite, c.html);
      return boite;
    }
    // Réponse à écrire (« ✍️ Ma réponse ») : gardée pour ce compte.
    const boite = el("div");
    const lire = () => {
      const texte = el("div.markdown");
      inserer(texte, c.html);
      boite.replaceChildren(el("div.atelier-texte.atelier-reponse", { ondblclick: ecrire }, texte,
        el("button.button.small", { type: "button", onclick: ecrire, title: "Écrire ma réponse (ou double-clic)" }, "✎ Écrire")));
    };
    const ecrire = () => {
      const initial = c.source;
      let enregistre = c.source;
      let minuterie;
      const champ = el("textarea", { "aria-label": "Ma réponse (Markdown)", maxlength: REPONSE_MAX,
        rows: Math.min(20, Math.max(5, c.source.split("\n").length + 2)) });
      champ.value = c.source;
      const etat = el("span.atelier-etat", { role: "status" });
      // Brouillon enregistré en cours de frappe : rien n'est perdu si la page se ferme.
      const sauver = async (options) => {
        clearTimeout(minuterie);
        const texte = champ.value;
        if (texte === enregistre) return true;
        try {
          const { html } = await api(D.urls.cellule, { chemin: D.chemin, cellule: c.id, source: texte }, options);
          enregistre = c.source = texte;
          c.html = html;
          etat.textContent = "Brouillon enregistré";
          return true;
        } catch (e) {
          etat.textContent = "Non enregistré";
          avertir("Non enregistré : " + e.message);
          return false;
        }
      };
      brouillons.add(sauver);
      const fermer = () => { brouillons.delete(sauver); lire(); };
      const valider = async () => { if (await sauver()) fermer(); };
      const annuler = async () => {
        if (champ.value !== initial && !window.confirm("Abandonner ce que tu viens d'écrire ?")) return;
        champ.value = initial;
        if (await sauver()) fermer();
      };
      champ.addEventListener("input", () => {
        etat.textContent = "";
        clearTimeout(minuterie);
        minuterie = setTimeout(sauver, 1500);
      });
      champ.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey || e.shiftKey)) { e.preventDefault(); valider(); }
        if (e.key === "Escape") { e.preventDefault(); annuler(); }
      });
      boite.replaceChildren(el("div.atelier-redaction", {}, champ, el("div.atelier-actions", {},
        el("button.button.small.primary", { type: "button", onclick: valider }, "Enregistrer"),
        el("button.button.small", { type: "button", onclick: annuler }, "Annuler"),
        el("span.muted", {}, "Ctrl+Entrée : enregistrer"), etat)));
      champ.focus();
    };
    lire();
    return boite;
  }

  // ---------- Étapes ----------

  const vues = new Map();

  function majEtats(etats) {
    for (const e of D.etapes) if (e.exercice) e.etat = etats[e.exercice] ?? null;
    dessinerPlan();
    for (const e of D.etapes) e.afficherBilan?.();
  }

  async function noter(etape, reussi) {
    try {
      const { etat } = await api(D.urls.noter, { chemin: D.chemin, exercice: etape.exercice, reussi });
      etape.etat = etat;
      dessinerPlan();
      etape.afficherBilan();
    } catch (e) {
      avertir(e.message);
    }
  }

  function vueEtape(etape) {
    if (vues.has(etape.id)) return vues.get(etape.id);
    const corps = etape.cellules.filter((c) => !c.bilan).map((c) => {
      if (c.type === "markdown") return vueTexte(c);
      if (c.type === "code") return new Programme(etape, c).boite;
      return el("pre.atelier-brut", {}, c.source);
    });
    const vue = el("div.atelier-etape", {}, corps);
    if (etape.exercice) {
      const bilan = el("div.atelier-bilan");
      etape.afficherBilan = () => bilan.replaceChildren(caseEtat(etape.etat),
        el("span", {}, `Exercice ${infosEtat(etape.etat)[2]}`),
        el("button.button.small", { type: "button", onclick: () => noter(etape, true), disabled: etape.etat === "réussi" }, "✓ Je l'ai réussi"),
        el("button.button.small", { type: "button", onclick: () => noter(etape, false), disabled: etape.etat === "à revoir" }, "↻ À revoir"));
      etape.afficherBilan();
      vue.append(bilan);
    }
    vues.set(etape.id, vue);
    return vue;
  }

  let courante = null;

  function dessinerPlan({ replier = false } = {}) {
    const lien = (e) => el("a" + (e === courante ? ".actif" : ""), { href: "#" + encodeURIComponent(e.id), "aria-current": e === courante && "step" },
      e.exercice ? caseEtat(e.etat) : null, el("span", {}, e.titre));
    // Tutoriel : les leçons d'abord, puis les exercices.
    const exercices = D.numerote ? D.etapes.filter((e) => e.exercice) : [];
    const lecons = D.etapes.filter((e) => !exercices.includes(e));
    const garder = [...plan.querySelectorAll(".cahier-chemin, .cahier-titre")];
    const liste = el("div.cahier-liste", {}, lecons.map(lien), exercices.length ? [el("h2", {}, "Exercices"), exercices.map(lien)] : []);
    const ouvert = !replier && (plan.querySelector("details")?.open ?? false);
    plan.replaceChildren(...garder, el("details.cahier-sommaire", { open: ouvert },
      el("summary", {}, `Étape ${D.etapes.indexOf(courante) + 1} sur ${D.etapes.length}`)), liste);
    // Petits écrans : la liste se replie dans « Étape n sur N ».
    plan.querySelector("details").append(liste.cloneNode(true));
  }

  function etapeDe(ancre) {
    const id = decoder(ancre || "").replace(/^cell-id=/, "");
    return D.etapes.find((e) => e.id === id) || D.etapes.find((e) => e.cellules.some((c) => c.id === id)) || null;
  }

  function afficher() {
    if (!zone.isConnected) { // page quittée sans rechargement (plein écran)
      window.removeEventListener("hashchange", afficher);
      return;
    }
    const ancre = location.hash.slice(1);
    let etape = etapeDe(ancre);
    // Lien vers un titre ou une note de bas de page de l'étape affichée : le navigateur s'en charge.
    if (!etape && ancre && courante && document.getElementById(decoder(ancre))) return;
    etape = etape || courante || D.etapes[0];
    if (!etape) {
      zone.replaceChildren(el("p.muted", {}, "Ce notebook est vide."));
      return;
    }
    const changement = etape !== courante;
    courante = etape;
    const i = D.etapes.indexOf(etape);
    const voisin = (e, texte) => (e ? el("a.button", { href: "#" + encodeURIComponent(e.id) }, texte(e.titre))
      : el("a.button", { href: D.urls.accueil }, "Retour à l'atelier"));
    zone.replaceChildren(vueEtape(etape), el("nav.atelier-pied", { "aria-label": "Étapes voisines" },
      voisin(D.etapes[i - 1], (t) => "← " + t), voisin(D.etapes[i + 1], (t) => t + " →")));
    dessinerPlan({ replier: changement });
    for (const champ of document.querySelectorAll("[data-atelier-fichiers] [data-etape]")) champ.value = etape.id;
    if (changement) {
      [...plan.querySelectorAll(".actif")].find((a) => a.offsetParent)?.scrollIntoView({ block: "nearest" });
      const cible = ancre && document.getElementById(decoder(ancre));
      if (cible) cible.scrollIntoView();
      else window.scrollTo(0, 0);
    }
    document.title = `${etape.titre} · ${D.titre}`;
    try {
      localStorage.setItem(DERNIER, JSON.stringify({ lien: location.pathname + "#" + encodeURIComponent(etape.id), titre: `${D.titre} · ${etape.titre}` }));
    } catch { /* stockage indisponible */ }
  }

  // ---------- Fichiers créés (panneau de droite) ----------

  const tailleLisible = (o) => (o < 1024 ? `${o} octets` : o < 1048576 ? `${(o / 1024).toFixed(1)} Ko` : `${(o / 1048576).toFixed(1)} Mo`)
    .replace(".", ",");

  async function rafraichirFichiers() {
    const panneau = document.querySelector("[data-atelier-fichiers]");
    if (!panneau || !D.urls.fichiers) return;
    let liste;
    try {
      ({ fichiers: liste } = await api(D.urls.fichiers));
    } catch { return; /* la liste se mettra à jour au prochain chargement */ }
    const ul = panneau.querySelector("ul");
    ul.replaceChildren(...liste.map((f) => el("li", {}, el("a", { href: f.url, download: true }, f.nom), " ",
      el("span.muted", {}, tailleLisible(f.taille)))));
    ul.hidden = !liste.length;
    panneau.querySelector("form").hidden = !liste.length;
    panneau.querySelector("p.muted").hidden = !!liste.length;
  }

  // ---------- Page quittée ----------

  /** Enregistre tout ce qui ne l'est pas encore (keepalive : la requête survit à la page). */
  function toutEnregistrer() {
    for (const p of programmes) p.enregistrer({ keepalive: true });
    for (const sauver of brouillons) sauver({ keepalive: true });
  }

  window.addEventListener("hashchange", afficher);
  // Mobile : la page peut être tuée en arrière-plan sans « pagehide ».
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") toutEnregistrer(); });
  window.addEventListener("pagehide", () => {
    toutEnregistrer();
    for (const p of programmes) p.abandonner();
  });
  afficher();
})();
