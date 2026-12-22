#!/usr/bin/env python3
"""Fabrique le jeu d'essai commun aux éditeurs (docs/essai-editeurs.md).

Huit plans synthétiques d'une compagnie de théâtre fictive, environ 5 minutes,
comme filmés au téléphone : paysage et portrait, H.264 et HEVC, rotation en
métadonnée, son difficile. Aucun visage, aucune voix enregistrée, aucune
donnée réelle : images dessinées par FFmpeg, voix de synthèse Piper.

    python3 fabrique_jeu_essai.py --sortie /dossier/jetable --voix /dossier/voix --piper /chemin/venv/bin/piper

Écrit <sortie>/plans/*.mp4|mov (à importer), <sortie>/voix-pure/*.wav (voix sans
bruit, pour mesurer les coupes en pleine parole), <sortie>/verite.json (texte et
instants de chaque phrase) et <sortie>/SHA256SUMS. Ne rien ajouter à Git.

Besoins : FFmpeg avec libx264, libx265 et drawtext ; piper-tts 1.5 ou plus ; les
voix de https://huggingface.co/rhasspy/piper-voices (dossier fr/fr_FR) :
  fr_FR-siwis-medium  corpus SIWIS, CC BY 4.0
  fr_FR-upmc-medium   corpus UPMC Jessica et Pierre, CC BY-SA 4.0
  fr_FR-gilles-low    CC0
"""
import argparse
import hashlib
import json
import subprocess
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VOIX = {
    "lea": ("fr_FR-siwis-medium", 0),
    "jeanne": ("fr_FR-upmc-medium", 0),
    "pierre": ("fr_FR-upmc-medium", 1),
    "gilles": ("fr_FR-gilles-low", 0),
}
# Chaque plan : phrases (voix, texte, silence après en s), bruit de fond, image.
PLANS = [
    dict(id="p01-annonce", genre="annonce", taille=(1920, 1080), fps=30, fond="0x3b1f4a", codec="libx264",
         bruit="piece", phrases=[
        ("lea", "Bonjour à toutes et à tous, ici la compagnie du Tilleul.", 1.6),
        ("lea", "Dans trois semaines, nous jouons notre nouvelle pièce, Le Jardin des absents.", 2.8),
        ("lea", "C'est une comédie un peu triste, avec cinq comédiens et un accordéon.", 1.2),
        ("lea", "Aujourd'hui, on vous emmène dans les coulisses de la création.", 3.5),
        ("lea", "Vous allez voir les répétitions, les costumes et quelques fous rires.", 1.4),
        ("lea", "Suivez-nous, c'est par ici.", 2.0)]),
    dict(id="p02-coulisses", genre="coulisses", taille=(1920, 1080), fps=30, fond="0x1f3b4a", codec="libx264",
         bruit="couloir", phrases=[
        ("jeanne", "Alors là, nous sommes derrière le rideau, juste avant la répétition.", 2.2),
        ("jeanne", "Le décor vient d'arriver ce matin, il sent encore la peinture fraîche.", 1.5),
        ("jeanne", "Chaque porte s'ouvre des deux côtés, pour changer de lieu en dix secondes.", 4.0),
        ("jeanne", "On a construit tout ça avec du bois récupéré dans l'ancienne école.", 1.8),
        ("jeanne", "Le soir, on démonte tout, parce que la salle sert aussi de cantine.", 2.0),
        ("jeanne", "Attention à la marche, tout le monde tombe dessus au moins une fois.", 2.5)]),
    dict(id="p03-repetition-bruyante", genre="bruyant", taille=(1920, 1080), fps=30, fond="0x5a2a12", codec="libx264",
         bruit="chantier", phrases=[
        ("gilles", "On reprend la scène deux, depuis l'entrée de Camille.", 2.4),
        ("gilles", "Tu entres plus lentement, comme si tu avais peur de réveiller quelqu'un.", 2.0),
        ("gilles", "Et la lumière descend seulement quand tu poses la valise.", 3.0),
        ("gilles", "Voilà, c'est exactement ça, on garde cette intention.", 1.6),
        ("gilles", "Camille, regarde la porte, pas le public, sinon on perd le mystère.", 2.2),
        ("gilles", "Encore une fois, et ensuite on fait une pause.", 2.0)]),
    dict(id="p04-reprise-ratee", genre="reprise ratée", taille=(1920, 1080), fps=30, fond="0x20402a", codec="libx265",
         bruit="piece", phrases=[
        ("pierre", "Je m'appelle Pierre et dans la pièce, je joue le facteur qui ne distribue", 1.0, "rate"),
        ("pierre", "Non, pardon, je recommence.", 2.2, "rate"),
        ("pierre", "Je m'appelle Pierre et dans la pièce, je joue le facteur qui ne distribue jamais les lettres.", 1.8),
        ("pierre", "Il les garde toutes dans une armoire, parce qu'il a peur des mauvaises nouvelles.", 2.6),
        ("pierre", "C'est mon premier grand rôle, et je dors très mal en ce moment.", 1.5),
        ("pierre", "Mais quand la salle rit, on oublie tout le reste.", 2.0)]),
    dict(id="p05-inutile", genre="inutile", taille=(1920, 1080), fps=30, fond="0x080808", codec="libx264",
         bruit="poche", duree=40, phrases=[]),
    dict(id="p06-costumes-portrait", genre="coulisses", taille=(1080, 1920), fps=30, fond="0x4a3b1f", codec="libx265",
         rotation=True, bruit="piece", phrases=[
        ("jeanne", "Pour les costumes, on a tout trouvé dans des greniers et des vide-greniers.", 3.4),
        ("jeanne", "Ce manteau appartenait à un chef de gare, il pèse presque quatre kilos.", 2.0),
        ("jeanne", "La robe verte, on l'a recousue trois fois depuis lundi.", 4.2),
        ("jeanne", "Les chaussures sont trop grandes, alors on met du papier journal au fond.", 2.0),
        ("jeanne", "Et le chapeau, personne ne sait d'où il vient.", 1.6),
        ("jeanne", "On l'a gardé, parce qu'il fait rire tout le monde.", 2.0)]),
    dict(id="p07-ambiance-plateau", genre="ambiance", taille=(1920, 1080), fps=30, fond="0x12305a", codec="libx264",
         bruit="musique", duree=36, phrases=[]),
    dict(id="p08-annonce-finale", genre="annonce", taille=(1080, 1920), fps=30, fond="0x5a1230", codec="libx264",
         bruit="piece", phrases=[
        ("lea", "La première a lieu le vendredi seize janvier, à vingt heures trente.", 1.8),
        ("lea", "C'est à la salle des fêtes de Valmorin, l'entrée est à prix libre.", 2.4),
        ("lea", "Il reste une quarantaine de places, alors réservez vite.", 1.5),
        ("lea", "Le lien est juste en dessous de la vidéo.", 1.4),
        ("lea", "Merci à toute l'équipe, et à très bientôt au théâtre.", 2.5)]),
]
# Bruits de fond, tous synthétiques. {d} : durée. Sortie étiquetée [bruit].
BRUITS = {
    "piece": "anoisesrc=d={d}:c=brown:a=0.02:r=48000:seed=1,lowpass=f=900[bruit]",
    "couloir": "anoisesrc=d={d}:c=pink:a=0.035:r=48000:seed=2[a];sine=f=100:d={d}:r=48000,volume=0.02[b];"
               "[a][b]amix=2:normalize=0[bruit]",
    # Perceuse par intermittence, coups de marteau et souffle fort.
    "chantier": "anoisesrc=d={d}:c=pink:a=0.16:r=48000:seed=3[a];"
                "aevalsrc='0.10*sin(2*PI*180*t)*(0.6+0.4*sin(2*PI*23*t))*lt(mod(t,9),3.2)':d={d}:s=48000[b];"
                "aevalsrc='0.45*exp(-38*mod(t,0.85))*sin(2*PI*310*t)*gt(mod(t,14),7)':d={d}:s=48000[c];"
                "[a][b][c]amix=3:normalize=0[bruit]",
    "poche": "anoisesrc=d={d}:c=brown:a=0.35:r=48000:seed=4,tremolo=f=2.3:d=0.9,lowpass=f=500[bruit]",
    "musique": "aevalsrc='0.10*(sin(2*PI*220*t)+0.6*sin(2*PI*(261.63+68*gt(mod(t,4),2))*t)"
               "+0.5*sin(2*PI*329.63*t))*(0.55+0.45*sin(2*PI*0.5*t))':d={d}:s=48000[m];"
               "anoisesrc=d={d}:c=pink:a=0.02:r=48000:seed=5[n];[m][n]amix=2:normalize=0[bruit]",
}


def lance(*args):
    r = subprocess.run([str(a) for a in args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"échec : {' '.join(map(str, args))[:600]}\n{r.stderr[-1500:]}")
    return r.stdout


def duree_wav(chemin):
    with wave.open(str(chemin)) as w:
        return w.getnframes() / w.getframerate()


def fabrique(plan, sortie, voix, piper, tmp):
    phrases, t = [], 1.5
    for i, (nom, texte, silence, *marque) in enumerate(plan["phrases"]):
        modele, locuteur = VOIX[nom]
        wav = tmp / f"{plan['id']}-{i}.wav"
        texte_f = wav.with_suffix(".txt")
        texte_f.write_text(texte, encoding="utf-8")
        # Bruits internes à zéro : la synthèse est alors reproductible.
        lance(piper, "-m", voix / f"{modele}.onnx", "-s", locuteur, "-i", texte_f, "-f", wav,
              "--noise-scale", 0, "--noise-w-scale", 0)
        d = duree_wav(wav)
        phrases.append(dict(debut=round(t, 3), fin=round(t + d, 3), voix=nom, texte=texte,
                            ratee=bool(marque), wav=wav))
        t += d + silence
    duree = round(plan.get("duree") or t, 2)
    pure = sortie / "voix-pure" / f"{plan['id']}.wav"
    entrees, filtres = [], []
    for i, p in enumerate(phrases):
        entrees += ["-i", p["wav"]]
        filtres.append(f"[{i}:a]aresample=48000,adelay={round(p['debut'] * 1000)}:all=1[v{i}]")
    filtres.append(f"anullsrc=r=48000:cl=mono:d={duree}[vide]")
    filtres.append("[vide]" + "".join(f"[v{i}]" for i in range(len(phrases)))
                   + f"amix={len(phrases) + 1}:normalize=0:duration=first,atrim=0:{duree}[out]")
    lance("ffmpeg", "-y", "-v", "error", *entrees, "-filter_complex", ";".join(filtres), "-map", "[out]",
          "-c:a", "pcm_s16le", pure)

    l, h = plan["taille"]
    video = tmp / f"{plan['id']}.mp4"
    # Image : fond uni, projecteur mobile, bande qui bouge, nom et horloge du plan.
    dessin = (
        f"color=c={plan['fond']}:s={l}x{h}:r={plan['fps']}:d={duree},noise=alls=6:allf=t,"
        f"drawtext=font=DejaVu Sans:text='◯':fontsize={h // 3}:fontcolor=white@0.25:"
        f"x='(w-tw)/2+w/4*sin(t/2)':y='(h-th)/2+h/9*cos(t/3)',"
        f"drawbox=x=0:y=ih*0.86:w=iw:h=ih*0.02:color=0xe0b040:t=fill,"
        f"drawtext=font=DejaVu Sans:text='{plan['id']}':fontsize={min(l, h) // 16}:fontcolor=white:x=(w-tw)/2:y=h*0.12,"
        f"drawtext=font=DejaVu Sans Mono:text='%{{pts\\:hms}}':fontsize={min(l, h) // 14}:fontcolor=yellow:x=(w-tw)/2:y=h*0.22[v]"
    )
    if plan.get("rotation"):  # le capteur est en paysage : pixels couchés, rotation en métadonnée
        dessin = dessin[:-3] + ",transpose=2[v]"
    # Voix lointaine : filtre passe-haut, écho court, niveau faible comme un micro de téléphone.
    son = (f"[0:a]highpass=f=160,lowpass=f=7500,aecho=0.8:0.6:23|41:0.25|0.15,volume=0.55[p];"
           f"{BRUITS[plan['bruit']].format(d=duree)};[p][bruit]amix=2:normalize=0,alimiter=limit=0.95[a]")
    debit = ["-preset", "ultrafast", "-crf", "24", "-pix_fmt", "yuv420p", "-threads", "2"]
    if plan["codec"] == "libx265":
        debit += ["-tag:v", "hvc1", "-x265-params", "log-level=error:pools=2"]
    lance("ffmpeg", "-y", "-v", "error", "-i", pure, "-filter_complex", dessin + ";" + son, "-map", "[v]",
          "-map", "[a]", "-c:v", plan["codec"], *debit, "-c:a", "aac", "-b:a", "128k", "-ac", "1", "-t", duree, video)
    ext = "mov" if plan["codec"] == "libx265" else "mp4"
    final = sortie / "plans" / f"{plan['id']}.{ext}"
    rot = ["-display_rotation", "-90"] if plan.get("rotation") else []
    lance("ffmpeg", "-y", "-v", "error", *rot, "-i", video, "-c", "copy", "-movflags", "+faststart", final)
    for p in phrases:
        del p["wav"]
    return dict(id=plan["id"], fichier=f"plans/{final.name}", genre=plan["genre"], duree=duree, phrases=phrases)


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--sortie", type=Path, required=True)
    a.add_argument("--voix", type=Path, required=True)
    a.add_argument("--piper", default="piper")
    o = a.parse_args()
    for d in ("plans", "voix-pure"):
        (o.sortie / d).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(4) as ex:
        plans = list(ex.map(lambda p: fabrique(p, o.sortie, o.voix, o.piper, Path(tmp)), PLANS))
    (o.sortie / "verite.json").write_text(json.dumps(plans, ensure_ascii=False, indent=1), encoding="utf-8")
    sommes = [f"{hashlib.sha256((o.sortie / p['fichier']).read_bytes()).hexdigest()}  {p['fichier']}" for p in plans]
    (o.sortie / "SHA256SUMS").write_text("\n".join(sommes) + "\n")
    print(f"{len(plans)} plans, {sum(p['duree'] for p in plans):.1f} s")


if __name__ == "__main__":
    main()
