# Bulletin AROME du soir

Chaque après-midi, une prévision de la nuit (18 h à 9 h, heure de Paris) au point d'une commune : température de
surface du modèle AROME, point de rosée, pluie et neige, avec les risques de gel, de givre et de verglas **estimés** à
partir d'elles. Ce n'est pas une mesure de la chaussée.

- Calcul : le script bulletin_hl10.py (commande calculer), lecture des paquets AROME 0,025° publiés sur
  [meteo.data.gouv.fr](https://meteo.data.gouv.fr) par Météo-France, sous Licence Ouverte (Etalab 2.0).
- Planification : le workflow « Bulletin HL10 » de GitHub Actions, deux créneaux par jour ; envoi
  par un service tiers dont l'adresse et le jeton sont des secrets du dépôt.
- Les artefacts de chaque passage ne contiennent que le bulletin et des témoins d'exécution, sans aucune adresse.

Ce dépôt est une copie publiée automatiquement : les modifications se font ailleurs, aucune contribution n'est
attendue ici.
