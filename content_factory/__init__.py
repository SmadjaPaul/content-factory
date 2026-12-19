"""Content Factory — contrats métier et format intermédiaire de montage (PRD-208).

Point d'entrée pour l'orchestrateur (Hermes) et les workers :
:mod:`content_factory.commands` (commandes idempotentes),
:mod:`content_factory.edit` (contrat de montage ``edit-document/v1``),
:mod:`content_factory.entities` (entités validées par le schéma versionné),
:mod:`content_factory.lifecycle` (cycle de vie) et :mod:`content_factory.schema`
(schémas versionnés). Schémas : ``content_factory/schemas/v1/``.
"""
