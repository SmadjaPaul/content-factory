"use strict";
// Tout texte venant du serveur passe par textContent : jamais d'innerHTML.
const $ = (id) => document.getElementById(id);
let session = null, courante = null, fiche = null, minuterie = null, avant = {}, horsLigne = false;

const ETAPES = { draft: "En attente d'un rush", ingest: "Rush reçu", analysis: "Analyse", edit: "En montage",
  review: "En relecture", approved: "Validée" };
const ETATS = { en_attente: "En attente", en_cours: "En cours", fait: "Terminé", echec: "Échec", bloque: "En attente d'un agent",
  non_realisable: "Non réalisable" };
const SORTES = { montage: "Montage", apercu: "Préparation de la vidéo", export: "Export", correction: "Correction" };

function el(balise, texte, attributs = {}) {
  const e = document.createElement(balise);
  if (texte != null) e.textContent = texte;
  for (const [k, v] of Object.entries(attributs)) e.setAttribute(k, v);
  return e;
}

function signaler(message) {
  $("erreur").textContent = message || "";
  $("erreur").hidden = !message;
}

async function api(chemin, corps) {
  // L'utilisateur que cette page affiche : le serveur refuse si un autre onglet l'a changé.
  const headers = session.utilisateur ? { "X-Utilisateur": session.utilisateur } : {};
  const options = corps === undefined ? { headers } : {
    method: "POST", body: JSON.stringify(corps),
    headers: { ...headers, "Content-Type": "application/json", "X-CSRF": session.csrf } };
  let reponse;
  try { reponse = await fetch("/api/" + chemin, options); }
  catch { throw new Error("Le serveur local ne répond pas. Est-il toujours lancé ?"); }
  const objet = await reponse.json().catch(() => ({}));
  if (reponse.status === 401 || objet.recharger) {
    location.reload();
    return new Promise(() => {});
  }
  if (!reponse.ok) throw new Error(objet.erreur || "La demande a échoué.");
  return objet;
}

// Une action à la fois par bouton, erreur affichée, puis rafraîchissement.
async function agir(bouton, action) {
  signaler("");
  horsLigne = false;
  if (bouton) bouton.disabled = true;
  try { await action(); } catch (e) { signaler(e.message); }
  if (bouton) bouton.disabled = false;
  await rafraichir();
}

async function demarrer() {
  session = await (await fetch("/api/session")).json();
  const connecte = Boolean(session.utilisateur);
  $("accueil").hidden = connecte;
  $("espace").hidden = !connecte;
  $("qui").hidden = !connecte;
  courante = fiche = null;
  avant = {};
  clearTimeout(minuterie);
  for (const id of ["liste", "lecteur", "video-gauche", "video-droite", "attente", "demandes", "exports", "travaux"]) $(id).replaceChildren();
  $("fiche").hidden = true;
  $("rien").hidden = false;
  $("envoi").reset();
  $("demande").reset();
  $("envoi").elements.fichier.accept = session.extensions.join(",");
  $("choix").replaceChildren(...session.utilisateurs.map((u) => {
    const b = el("button", u.nom, { type: "button" });
    b.onclick = () => agir(b, async () => { await api("connexion", { utilisateur: u.id }); await demarrer(); });
    return b;
  }));
  if (connecte) {
    $("nom").textContent = session.utilisateurs.find((u) => u.id === session.utilisateur).nom;
    await rafraichir();
  }
}

async function rafraichir() {
  if (!session || !session.utilisateur) return;
  clearTimeout(minuterie);
  try {
    const { productions, agent } = await api("productions");
    $("agent").hidden = agent.pret;
    $("agent-message").textContent = agent.message || "";
    $("agent-commande").textContent = agent.commande || "";
    $("agent-commande").hidden = !agent.commande;
    $("liste-vide").hidden = productions.length > 0;
    si("liste", [productions, courante], () => $("liste").replaceChildren(...productions.map((p) => {
      const b = el("button", p.titre, { type: "button", "aria-current": String(p.production_id === courante) });
      b.append(el("br"), el("small", `${ETAPES[p.etape] || p.etape} · ${p.ratio}`));
      b.onclick = () => { ouvrir(p.production_id); };
      const li = el("li");
      li.append(b);
      return li;
    })));
    if (courante) {
      const id = courante;
      const recu = await api("productions/" + id);
      if (id !== courante) return;
      fiche = recu;
      afficher();
    }
    if (horsLigne) { horsLigne = false; signaler(""); }
  } catch (e) { horsLigne = true; signaler(e.message); }
  const actif = fiche && fiche.travaux.some((t) => t.etat === "en_attente" || t.etat === "en_cours");
  clearTimeout(minuterie);
  minuterie = setTimeout(rafraichir, actif ? 1500 : 10000);
}

function ouvrir(id) {
  courante = id;
  fiche = null;
  avant = {};
  signaler("");
  for (const x of ["lecteur", "video-gauche", "video-droite", "attente"]) $(x).replaceChildren();
  for (const x of ["version", "gauche", "droite"]) $(x).replaceChildren();
  $("envoi").reset();
  $("demande").reset();
  $("fiche").hidden = true;
  rafraichir();
}

// Ne redessine que ce qui a changé : sinon les vidéos et la saisie repartiraient de zéro.
function si(cle, donnees, dessiner) {
  const texte = JSON.stringify(donnees);
  if (avant[cle] !== texte) { avant[cle] = texte; dessiner(); }
}

const numero = (id) => Number($(id).value);
const version = (n) => fiche.versions.find((v) => v.version === n);
const duree = (ms) => { const s = Math.round(ms / 1000); return `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`; };

function options(select, defaut) {
  const garde = select.value;
  select.replaceChildren(...fiche.versions.map((v) => el("option",
    `Version ${v.version} · ${duree(v.duree_ms)}${v.approuvee ? " · validée" : ""}`, { value: v.version })));
  select.value = garde || defaut;
}

function lecteur(zone, n) {
  const v = version(n);
  if (!v) { $(zone).replaceChildren(); return; }
  const travail = fiche.travaux.filter((t) => t.sorte === "apercu" && t.version === n).pop();
  si(zone, [courante, n, v.video, travail && travail.etat, travail && travail.raison], () => {
    if (v.video) {
      $(zone).replaceChildren(el("video", null, { controls: "", preload: "metadata", playsinline: "",
        class: fiche.production.ratio === "9:16" ? "vertical" : "horizontal",
        src: `/api/productions/${courante}/versions/${n}/video`, "aria-label": `Version ${n}` }));
      return;
    }
    const attente = travail && (travail.etat === "en_attente" || travail.etat === "en_cours");
    $(zone).replaceChildren(el("p", attente ? "La vidéo se prépare…" : (travail && travail.raison) || "Vidéo pas encore préparée.", { class: "vide" }));
    if (!attente) {
      const b = el("button", "Préparer la vidéo", { type: "button", class: "discret" });
      b.onclick = () => agir(b, () => api(`productions/${courante}/versions/${n}/apercu`, {}));
      $(zone).append(b);
    }
  });
}

function videos() {
  lecteur("lecteur", numero("version"));
  if (fiche.versions.length > 1) {
    lecteur("video-gauche", numero("gauche"));
    lecteur("video-droite", numero("droite"));
  }
  const v = version(numero("version"));
  if (!v) return;
  // Seule une version de l'agent répond à une demande écrite.
  si("resume", v, () => $("resume").replaceChildren(
    ...[v.auteur === "agent" && v.message && `Demande : ${v.message}`, ...v.resume].filter(Boolean).map((t) => el("li", t))));
  const derniere = fiche.versions[fiche.versions.length - 1];
  $("valider").disabled = v !== derniere || (fiche.production.etape === "approved" && v.approuvee);
  $("valider").textContent = v.approuvee ? "Version validée" : "Valider cette version";
  $("revenir").disabled = v === derniere;
  $("pourquoi").hidden = v !== derniere || fiche.versions.length < 2;
}

const MODES = { draft: "Brouillon", schedule: "Programmée", now: "Immédiate" };

function publication(p) {
  const id = courante;
  const { integration_id, network, ...reglages } = p.integration;
  const li = el("li");
  li.append(el("p", `Format : ${p.ratio || "inconnu"} · version ${p.version}`));
  li.append(el("p", `Compte : ${integration_id}${network ? " (" + network + ")" : ""}`));
  if (Object.keys(reglages).length) li.append(el("p", "Réglages : " + JSON.stringify(reglages)));
  li.append(el("p", `Mode : ${MODES[p.mode] || p.mode} · date : ${p.date || "aucune"}`));
  li.append(el("p", p.texte, { class: "texte" }));
  li.append(el("video", null, { controls: "", preload: "metadata", playsinline: "",
    class: p.ratio === "9:16" ? "vertical" : "horizontal",
    src: `/api/productions/${id}/publications/${p.publication_id}/video`, "aria-label": "Vidéo de cette publication" }));
  if (p.refus) li.append(el("p", `Refusée : ${p.refus.motif || "sans motif"}`, { class: "raison" }));
  const motif = el("textarea", null, { rows: "2", maxlength: "2000" });
  const etiquette = el("label", "Motif du refus ");
  etiquette.append(motif);
  const oui = el("button", "Approuver", { type: "button" });
  const non = el("button", "Refuser", { type: "button", class: "discret" });
  const decider = (b, decision) => agir(b, () => api(`productions/${id}/publications/${p.publication_id}/decision`,
    { decision, empreinte: p.empreinte, refus_vu: p.refus && p.refus.id, motif: motif.value }));
  oui.onclick = () => {
    if (confirm(`Approuver cette publication ? Cet accord valide aussi la version ${p.version}.`)) decider(oui, "approuver");
  };
  non.onclick = () => {
    if (!motif.value.trim()) { signaler("Écrivez le motif du refus."); return; }
    if (confirm(`Refuser ? Plus aucun export de la version ${p.version} n'est déposé avant un nouvel accord sur la version, et ce contenu reste bloqué tant que vous ne l'approuvez pas.`)) decider(non, "refuser");
  };
  const gestes = el("div", null, { class: "rangee" });
  gestes.append(oui);
  if (!p.refus) { gestes.append(non); li.append(etiquette); }
  li.append(gestes);
  return li;
}

function afficher() {
  const { production, versions, travaux } = fiche;
  $("rien").hidden = true;
  $("fiche").hidden = false;
  $("titre").textContent = production.titre;
  $("etape").textContent = `${ETAPES[production.etape] || production.etape} · ${production.ratio}`;

  const enCours = travaux.filter((t) => t.etat === "en_attente" || t.etat === "en_cours");
  const dernierMontage = travaux.filter((t) => t.sorte === "montage").pop();
  const visibles = [...enCours];
  if (dernierMontage && dernierMontage.etat === "echec" && !versions.length) visibles.push(dernierMontage);
  si("travaux", visibles, () => $("travaux").replaceChildren(...visibles.map((t) =>
    el("p", `${SORTES[t.sorte]} : ${ETATS[t.etat].toLowerCase()}${t.raison ? ". " + t.raison : "…"}`, { class: `travail ${t.etat}` }))));

  const monte = versions.length > 0;
  // L'étape 1 reste visible : la numérotation ne saute pas.
  $("envoi").hidden = monte;
  $("monter").hidden = monte;
  $("rush-etat").textContent = monte ? "Fait : rush reçu et monté. Pour un autre rush, créez une nouvelle vidéo."
    : production.etape === "draft" ? "Aucun rush pour le moment." : "Rush reçu. Vous pouvez lancer le montage.";
  $("monter").disabled = production.etape === "draft" || enCours.some((t) => t.sorte === "montage");
  for (const id of ["video", "publications", "correction", "comparer", "export"]) $(id).hidden = !monte;
  if (!monte) return;

  si("versions", versions.map((v) => [v.version, v.approuvee]), () => {
    const nouvelle = String(versions.length);
    const suivait = !$("version").value || Number($("version").value) === $("version").options.length;
    options($("version"), nouvelle);
    if (suivait) { $("version").value = nouvelle; }
    options($("gauche"), String(Math.max(1, versions.length - 1)));
    options($("droite"), nouvelle);
    if (versions.length === 2 && !avant.compare) { avant.compare = true; $("gauche").value = "1"; $("droite").value = "2"; }
  });
  $("une-seule").hidden = versions.length > 1;
  $("deux").hidden = versions.length < 2;
  videos();

  $("publications").hidden = fiche.publications.length === 0;
  si("attente", [courante, fiche.publications], () => $("attente").replaceChildren(...fiche.publications.map(publication)));

  const demandes = travaux.filter((t) => t.sorte === "correction").reverse();
  $("sans-demande").hidden = demandes.length > 0;
  si("demandes", demandes, () => $("demandes").replaceChildren(...demandes.map((d) => {
    const li = el("li");
    li.append(el("p", d.message));
    li.append(el("p", ETATS[d.etat] + (d.resultat ? ` : version ${d.resultat} créée` : ""), { class: d.etat }));
    if (d.raison) li.append(el("p", d.raison, { class: "raison" }));
    const impossible = d.etat === "non_realisable";
    if (d.reponse) li.append(el("p", (impossible ? "Rien n'a changé. " : "Réponse de l'agent : ") + d.reponse, { class: impossible ? "explication" : "vide" }));
    if (!d.resultat && (d.etat === "echec" || d.etat === "bloque" || impossible)) {
      const b = el("button", "Relancer", { type: "button", class: "discret" });
      b.onclick = () => agir(b, () => api(`demandes/${d.id}/relancer`, {}));
      li.append(b);
    }
    return li;
  })));

  const exports = travaux.filter((t) => t.sorte === "export").reverse();
  $("sans-export").hidden = exports.length > 0;
  si("exports", exports, () => $("exports").replaceChildren(...exports.map((x) => {
    const li = el("li", `Version ${x.version} en ${x.ratio} : ${ETATS[x.etat].toLowerCase()} `);
    if (x.raison) li.append(el("span", x.raison, { class: "raison" }));
    if (x.etat === "fait") li.append(el("a", `Télécharger (${x.ratio})`, { class: "bouton", href: `/api/exports/${x.id}/fichier`, download: "" }));
    return li;
  })));
}

$("sortir").onclick = () => agir($("sortir"), async () => { await api("deconnexion", {}); await demarrer(); });

$("nouvelle").onsubmit = (ev) => {
  ev.preventDefault();
  const f = ev.target;
  agir(f.querySelector("button"), async () => {
    const r = await api("productions", { titre: f.elements.titre.value, ratio: f.elements.ratio.value });
    f.reset();
    ouvrir(r.production_id);
  });
};

$("envoi").onsubmit = (ev) => {
  ev.preventDefault();
  const fichier = ev.target.elements.fichier.files[0], id = courante;
  if (!fichier) return;
  agir(ev.target.querySelector("button"), () => new Promise((ok, non) => {
    if (fichier.size > session.envoi_max) { non(new Error("Fichier trop gros.")); return; }
    const x = new XMLHttpRequest(), barre = $("avancement");
    const finir = (erreur) => { barre.hidden = true; if (erreur) non(new Error(erreur)); else { ev.target.reset(); ok(); } };
    x.open("POST", `/api/productions/${id}/rush`);
    x.setRequestHeader("Content-Type", "application/octet-stream");
    x.setRequestHeader("X-CSRF", session.csrf);
    x.setRequestHeader("X-Utilisateur", session.utilisateur);
    x.setRequestHeader("X-Nom", encodeURIComponent(fichier.name));
    barre.hidden = false;
    barre.value = 0;
    x.upload.onprogress = (p) => { if (p.lengthComputable) barre.value = 100 * p.loaded / p.total; };
    x.onload = () => {
      let r = {};
      try { r = JSON.parse(x.responseText); } catch { /* réponse illisible */ }
      if (r.recharger) { location.reload(); return; }
      finir(x.status < 300 ? null : r.erreur || "L'envoi a échoué.");
    };
    x.onerror = () => finir("L'envoi a été interrompu.");
    x.send(fichier);
  }));
};

$("monter").onclick = () => agir($("monter"), () => api(`productions/${courante}/montage`, {}));
for (const id of ["version", "gauche", "droite"]) $(id).onchange = videos;

$("valider").onclick = () => {
  const n = numero("version");
  if (confirm(`Valider la version ${n} ? C'est votre décision : aucun agent ne peut la prendre.`)) {
    agir($("valider"), () => api(`productions/${courante}/valider`, { version: n }));
  }
};
$("revenir").onclick = () => agir($("revenir"), async () => {
  const r = await api(`productions/${courante}/revenir`, { version: numero("version"), version_attendue: fiche.versions.length });
  $("version").value = "";
  return r;
});

$("demande").onsubmit = (ev) => {
  ev.preventDefault();
  const f = ev.target;
  agir(f.querySelector("button"), async () => {
    await api(`productions/${courante}/demandes`, { message: f.elements.message.value });
    f.reset();
  });
};

for (const b of document.querySelectorAll("[data-ratio]")) {
  b.onclick = () => agir(b, () => api(`productions/${courante}/versions/${numero("version")}/exports`, { ratio: b.dataset.ratio }));
}

$("ensemble").onclick = () => {
  const paire = [...document.querySelectorAll("#deux video")];
  const lire = paire.every((v) => v.paused);
  if (lire) paire.forEach((v) => { v.currentTime = paire[0].currentTime; });
  paire.forEach((v) => (lire ? v.play() : v.pause()));
};

demarrer().catch(() => signaler("Le serveur local ne répond pas."));
