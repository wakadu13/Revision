// Améliorations côté navigateur : dossier courant ouvert, coloration du code,
// formules (KaTeX) et diagrammes (Mermaid), chargés seulement si nécessaire.
(function () {
  const CDN = "https://cdn.jsdelivr.net/npm/";

  // Versions figées + empreinte SRI : le navigateur refuse un fichier modifié sur le CDN.
  function loadScript(src, integrity) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.integrity = integrity;
      s.crossOrigin = "anonymous";
      s.onload = resolve;
      s.onerror = reject;
      document.head.appendChild(s);
    });
  }

  // Chaque bibliothèque n'est chargée qu'une fois, même si plusieurs morceaux de page
  // (cellules de l'atelier C++, aperçu de l'éditeur) la demandent.
  const charges = {};
  function une(nom, src, integrity) {
    if (!charges[nom]) {
      charges[nom] = loadScript(src, integrity).catch((e) => {
        delete charges[nom];
        throw e;
      });
    }
    return charges[nom];
  }

  function loadStyle(href, integrity) {
    const l = document.createElement("link");
    l.rel = "stylesheet";
    l.href = href;
    l.integrity = integrity;
    l.crossOrigin = "anonymous";
    document.head.appendChild(l);
  }

  // Thème clair / sombre / automatique (réglage du système), retenu sur l'appareil.
  // Le choix est appliqué avant le rendu par un petit script de base.html ; ici :
  // le bouton, les feuilles de coloration du code et l'annonce aux autres scripts.
  const systemeSombre = window.matchMedia("(prefers-color-scheme: dark)");
  const theme = {
    get() {
      try { return localStorage.getItem("wiki-theme") || "auto"; } catch (e) { return "auto"; }
    },
    resolved() {
      const t = document.documentElement.dataset.theme;
      return t === "dark" || t === "light" ? t : systemeSombre.matches ? "dark" : "light";
    },
    set(valeur) {
      try { localStorage.setItem("wiki-theme", valeur); } catch (e) { /* stockage bloqué */ }
      if (valeur === "auto") delete document.documentElement.dataset.theme;
      else document.documentElement.dataset.theme = valeur;
      theme.apply();
    },
    cycle() {
      const suivant = { auto: "light", light: "dark", dark: "auto" };
      theme.set(suivant[theme.get()] || "auto");
    },
    apply() {
      const choix = theme.get();
      const actuel = theme.resolved();
      document.querySelectorAll("link[data-theme-css]").forEach((l) => { l.media = l.dataset.themeCss === actuel ? "all" : "not all"; });
      const noms = { auto: "automatique", light: "clair", dark: "sombre" };
      document.querySelectorAll("[data-theme-toggle]").forEach((b) => {
        b.dataset.themeState = choix;
        b.title = `Thème : ${noms[choix]} (clic : clair, sombre, automatique)`;
        b.querySelectorAll("svg").forEach((svg) => { svg.hidden = !svg.classList.contains("theme-ico-" + choix); });
      });
      window.dispatchEvent(new CustomEvent("wiki:theme", { detail: { theme: actuel, choix } }));
    },
  };
  window.wikiTheme = theme;
  theme.apply();
  systemeSombre.addEventListener("change", () => { if (theme.get() === "auto") theme.apply(); });
  document.addEventListener("click", (e) => {
    if (e.target.closest("[data-theme-toggle]")) theme.cycle();
  });

  // Sommaire : boutons « Tout déplier » / « Tout replier ».
  function folds(root) {
    const sommaire = root.querySelector(".sommaire");
    if (!sommaire) return;
    root.querySelectorAll("[data-fold]").forEach((button) => {
      button.addEventListener("click", () => {
        const open = button.dataset.fold === "open";
        sommaire.querySelectorAll("details").forEach((d) => { d.open = open; });
      });
    });
  }

  // Ouvre les dossiers de l'arborescence qui contiennent la note affichée.
  function openActiveFolder() {
    const active = document.querySelector(".tree-note.active");
    for (let el = active && active.parentElement; el; el = el.parentElement) {
      if (el.tagName === "DETAILS") el.open = true;
    }
  }

  // Application Android : le menu latéral est un tiroir (téléphone), ouvert d'un
  // glissement depuis le bord gauche et refermé d'un glissement vers la gauche ;
  // le bouton « retour » d'Android le referme d'abord (window.appliRetour).
  if (document.body.classList.contains("app")) {
    const toggle = document.getElementById("nav-toggle");
    const drawer = () => window.matchMedia("(max-width: 760px)").matches;
    window.addEventListener("pageshow", () => { toggle.checked = false; });
    let start = null;
    document.addEventListener("touchstart", (e) => {
      const t = e.touches[0];
      // Bord gauche élargi : les 20 premiers pixels servent au geste « retour » d'Android.
      start = drawer() && !document.body.classList.contains("plein-ecran") && (toggle.checked || t.clientX < 48)
        ? { x: t.clientX, y: t.clientY } : null;
    }, { passive: true });
    document.addEventListener("touchend", (e) => {
      if (!start) return;
      const t = e.changedTouches[0];
      const dx = t.clientX - start.x;
      if (Math.abs(dx) > 60 && Math.abs(dx) > 1.5 * Math.abs(t.clientY - start.y)) toggle.checked = dx > 0;
      start = null;
    }, { passive: true });
    window.appliRetour = () => {
      const dialog = document.querySelector("dialog[open]");
      if (dialog) {
        dialog.close();
        return true;
      }
      if (toggle.checked) {
        toggle.checked = false;
        return true;
      }
      return false;
    };
  }

  // Impression : bouton « Imprimer » (l'application Android imprime par son pont), et
  // encadrés repliés ouverts le temps de l'impression.
  document.addEventListener("click", (e) => {
    if (!e.target.closest || !e.target.closest("[data-imprimer]")) return;
    if (window.AppliNatif && window.AppliNatif.imprimer) window.AppliNatif.imprimer(document.title);
    else window.print();
  });
  let replies = [];
  window.addEventListener("beforeprint", () => {
    replies = [...document.querySelectorAll(".markdown details:not([open])")];
    replies.forEach((d) => { d.open = true; });
  });
  window.addEventListener("afterprint", () => {
    replies.forEach((d) => { d.open = false; });
    replies = [];
  });

  // Formulaires à confirmer (suppression, réinitialisation) : data-confirm, car la
  // politique de sécurité du site bloque les « onsubmit » écrits dans la page.
  document.addEventListener("submit", (e) => {
    const message = e.target.dataset && e.target.dataset.confirm;
    if (message && !window.confirm(message)) e.preventDefault();
  });

  // Ctrl+E sur une page : ouvre l'éditeur (comme Obsidian passe de la lecture à l'édition).
  document.addEventListener("keydown", (e) => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey || e.key.toLowerCase() !== "e") return;
    const editLink = document.querySelector("[data-edit-shortcut]");
    if (!editLink || e.target.closest("input, textarea, select, [contenteditable]")) return;
    e.preventDefault();
    window.location.href = editLink.href;
  });

  // Diagrammes, coloration du code et formules d'un morceau de page : appelé au
  // chargement, et par l'éditeur pour son mode « Lecture ».
  function enhance(root) {
    // Diagrammes Mermaid (```mermaid).
    const diagrams = root.querySelectorAll("pre > code.language-mermaid");
    if (diagrams.length) {
      const nodes = [];
      diagrams.forEach((code) => {
        const div = document.createElement("div");
        div.className = "mermaid";
        div.textContent = code.textContent;
        code.parentElement.replaceWith(div);
        nodes.push(div);
      });
      une("mermaid", CDN + "mermaid@11.17.2/dist/mermaid.min.js", "sha384-EOXBFmc3gx5mb+vn0vPvvGqACToJD24hhacX5Yx+8NUUQrHIle/Qi5Bg9o3zKwW2").then(() => {
        window.mermaid.initialize({ startOnLoad: false, theme: theme.resolved() === "dark" ? "dark" : "default" });
        window.mermaid.run({ nodes });
      }, () => { /* hors ligne : le texte du diagramme reste affiché */ });
    }

    // Coloration syntaxique.
    const blocks = root.querySelectorAll(".markdown pre code");
    if (blocks.length) {
      une("hljs", CDN + "@highlightjs/cdn-assets@11.12.0/highlight.min.js", "sha384-wjfDDhOPPdjtva8vWBhWeVprSpmxisEu5aYT3q1JyACqXpdKpo3PWZTMVq24MBix").then(() => {
        blocks.forEach((el) => { if (!el.dataset.highlighted) window.hljs.highlightElement(el); });
      }, () => { /* hors ligne : code sans couleurs */ });
    }

    // Formules LaTeX ($...$ et $$...$$).
    if (root.querySelector(".math")) {
      loadKatex().then((katex) => {
        root.querySelectorAll(".math").forEach((el) => {
          const block = el.classList.contains("math-block");
          const tex = el.textContent.trim().replace(/^\\[\[(]|\\[\])]$/g, "");
          katex.render(tex, el, { displayMode: block, throwOnError: false });
        });
      });
    }
  }

  // KaTeX, chargé une seule fois : pour les pages et pour l'aperçu en direct de l'éditeur.
  let katexReady = null;
  function loadKatex() {
    if (!katexReady) {
      loadStyle(CDN + "katex@0.16.47/dist/katex.min.css", "sha384-nH0MfJ44wi1dd7w6jinlyBgljjS8EJAh2JBoRad8a3VDw2K69vfaaqm4WnR+gXtA");
      katexReady = loadScript(CDN + "katex@0.16.47/dist/katex.min.js", "sha384-CwjPRVHTvLiMBFjEoij+QZViMV5rhTOIp7CJzl24JEqpRDA1sJFHVXXLURktbYYp")
        .then(() => window.katex);
    }
    return katexReady;
  }
  window.wikiKatex = loadKatex;

  // Préparation d'une page : au chargement, et après un changement de page sans
  // rechargement (plein écran, plein_ecran.js).
  function initPage(root) {
    folds(root);
    openActiveFolder();
    enhance(root);
  }

  initPage(document);
  window.wikiEnhance = enhance;
  window.wikiInitPage = initPage;

  // Lecture hors ligne : service worker du wiki (sw_wiki.js), hors application Android.
  if ("serviceWorker" in navigator && document.body.dataset.sw) {
    navigator.serviceWorker.register(document.body.dataset.sw, { scope: "/" }).catch(() => { /* HTTP simple : pas de hors ligne */ });
  }
})();
