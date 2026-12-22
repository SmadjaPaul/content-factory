"""Identités et jetons : humains (OIDC) et agents (identités techniques).

Deux natures de sujet coexistent dans la Content Factory :

* l'**humain**, authentifié par un jeton OIDC (Authentik) : c'est le seul
  qui peut approuver une publication (règle AGENTS.md) ;
* l'**agent** (orchestrateur Hermes, workers), porteur d'un jeton technique
  borné à des périmètres (*scopes*) et à une **délégation** accordée par un
  humain. Ses droits sont l'intersection des deux et du rôle courant de cet
  humain (contrôle dans ``commands.py``).

Un jeton d'agent ne peut jamais se substituer à un jeton humain : la
conversion d'un principal en « acteur humain » est refusée si le jeton
n'est pas un jeton OIDC.
"""

import base64
import hashlib
import hmac
import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

from .errors import InvalidRequest, PermissionDenied

#: Durée de tolérance sur les horodatages d'un jeton (dérive d'horloge).
DEFAULT_LEEWAY = 30


class TokenError(PermissionDenied):
    """Jeton refusé : signature, audience, issuer, expiration ou format."""


@dataclass(frozen=True)
class OidcToken:
    """Jeton OIDC vérifié : les groupes portent les droits d'accès."""

    subject: str
    display_name: str = ""
    email: str = ""
    groups: tuple[str, ...] = ()
    claims: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any]) -> "OidcToken":
        """Construit un jeton à partir des réclamations vérifiées."""
        sujet = claims.get("sub")
        subject = sujet.strip() if isinstance(sujet, str) else ""
        if not subject:
            raise InvalidRequest("jeton OIDC sans sujet (sub) textuel")
        groupes = claims.get("groups") or []
        if isinstance(groupes, str):
            groupes = [groupes]
        if not isinstance(groupes, (list, tuple)):
            raise InvalidRequest("jeton OIDC : groups doit être une liste")
        return cls(
            subject=subject,
            display_name=str(claims.get("name") or claims.get("preferred_username") or ""),
            email=str(claims.get("email") or ""),
            groups=tuple(sorted({str(g) for g in groupes})),
            claims=dict(claims),
        )


@dataclass(frozen=True)
class HumanPrincipal:
    """Sujet humain authentifié par OIDC."""

    subject: str
    display_name: str = ""
    email: str = ""
    groups: tuple[str, ...] = ()

    #: Nature du principal : un humain n'est jamais un agent.
    kind = "human"

    @property
    def is_agent(self) -> bool:
        return False

    def as_human(self) -> "HumanPrincipal":
        """Renvoie le principal humain (déjà un humain)."""
        return self

    def as_agent(self) -> "AgentPrincipal":
        """Refuse : un humain ne se déguise pas en agent technique."""
        raise PermissionDenied("un sujet humain ne peut pas être traité comme un agent")

    def to_actor(self):
        """Acteur du domaine (le sujet OIDC est l'identité)."""
        from .models import Actor

        return Actor(subject=self.subject, display_name=self.display_name or self.subject)


@dataclass(frozen=True)
class AgentPrincipal:
    """Sujet technique : orchestrateur ou worker."""

    subject: str
    scopes: tuple[str, ...] = ()
    display_name: str = ""
    #: Délégation au nom de laquelle l'agent agit ; sans elle, aucun droit.
    delegation_id: str = ""

    kind = "agent"

    @property
    def is_agent(self) -> bool:
        return True

    def as_human(self) -> HumanPrincipal:
        """Refuse : un agent ne porte jamais une décision humaine."""
        raise PermissionDenied("un agent ne peut pas être traité comme un humain")

    def as_agent(self) -> "AgentPrincipal":
        """Renvoie le principal agent (déjà un agent)."""
        return self

    def to_actor(self):
        """Acteur du domaine."""
        from .models import Actor

        return Actor(subject=self.subject, display_name=self.display_name or self.subject)


Principal = HumanPrincipal | AgentPrincipal


class IdentityProvider(Protocol):
    """Résout un jeton porteur en principal authentifié."""

    def resolve(self, token: str) -> Principal: ...


class StaticTokenDirectory:
    """Répertoire de jetons statiques : tests et POC sans OIDC.

    Chaque entrée associe un jeton à un principal ; un jeton inconnu est
    refusé comme un jeton falsifié.
    """

    def __init__(self, tokens: Mapping[str, Principal] | None = None) -> None:
        self._tokens = dict(tokens or {})

    def resolve(self, token: str) -> Principal:
        principal = self._tokens.get(token or "")
        if principal is None:
            raise PermissionDenied("jeton inconnu ou invalide")
        return principal


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64decode(texte: str) -> bytes:
    return base64.urlsafe_b64decode(texte + "=" * (-len(texte) % 4))


class JwtVerifier:
    """Vérifie un jeton OIDC signé en HMAC-SHA256 (Authentik).

    Le pod n'embarque aucune dépendance tierce : la vérification est faite
    avec la bibliothèque standard. Seul ``HS256`` est accepté : ``none`` et
    les algorithmes asymétriques non configurés sont refusés.
    """

    def __init__(self, *, issuer: str, audience: str, secret: bytes,
                 leeway: int = DEFAULT_LEEWAY, clock=time.time) -> None:
        if len(secret) < 32:
            raise InvalidRequest("le secret de vérification OIDC doit faire au moins 32 octets")
        self._issuer = issuer.rstrip("/")
        self._audience = audience
        self._secret = secret
        self._leeway = int(leeway)
        self._clock = clock

    def verify(self, token: str) -> OidcToken:
        """Vérifie la signature et les réservations, puis renvoie le jeton.

        Tout jeton mal formé lève :class:`TokenError` (refus 401/403), jamais
        une exception Python brute (qui deviendrait une erreur 500).
        """
        if not isinstance(token, str):
            raise TokenError("jeton mal formé")
        entete, charge = self._decode(token)
        if entete.get("alg") != "HS256":
            raise TokenError(f"algorithme de signature non supporté : {entete.get('alg')!r}")
        expected = hmac.new(self._secret, f"{entete['_corps']}.{charge}".encode("utf-8"),
                            hashlib.sha256).digest()
        # Comparaison en octets : un caractère non ASCII ne lève pas TypeError.
        recue = token.split(".")[2].encode("utf-8")
        if not hmac.compare_digest(_b64(expected).encode("ascii"), recue):
            raise TokenError("signature du jeton invalide")
        try:
            body = json.loads(_b64decode(charge))
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            raise TokenError("charge du jeton illisible") from exc
        if not isinstance(body, dict):
            raise TokenError("charge du jeton illisible")
        self._check_reservations(body)
        try:
            return OidcToken.from_claims(body)
        except InvalidRequest as exc:
            raise TokenError(str(exc)) from exc

    def _decode(self, token: str) -> tuple[dict[str, Any], str]:
        morceaux = token.split(".")
        if len(morceaux) != 3 or not all(morceaux):
            raise TokenError("jeton mal formé")
        try:
            entete = json.loads(_b64decode(morceaux[0]))
        except (ValueError, TypeError, RecursionError, OverflowError) as exc:
            raise TokenError("en-tête du jeton illisible") from exc
        if not isinstance(entete, dict):
            raise TokenError("en-tête du jeton illisible")
        entete["_corps"] = morceaux[0]
        return entete, morceaux[1]

    def _check_reservations(self, body: Mapping[str, Any]) -> None:
        """Vérifie l'issuer, l'audience et l'expiration du jeton."""
        issuer = str(body.get("iss") or "")
        if issuer.rstrip("/") != self._issuer:
            raise TokenError("issuer du jeton inattendu")
        audience = body.get("aud")
        audiences = audience if isinstance(audience, (list, tuple)) else [audience]
        if self._audience not in {str(a) for a in audiences}:
            raise TokenError("audience du jeton inattendue")
        maintenant = self._clock()
        # exp et iat sont obligatoires : un jeton sans expiration vaudrait
        # pour toujours.
        expiration = _numeric_claim(body, "exp", required=True)
        if expiration + self._leeway <= maintenant:
            raise TokenError("jeton expiré")
        emission = _numeric_claim(body, "iat", required=True)
        if emission - self._leeway > maintenant:
            raise TokenError("jeton émis dans le futur")
        depart = _numeric_claim(body, "nbf", required=False)
        if depart is not None and depart - self._leeway > maintenant:
            raise TokenError("jeton pas encore valide")


def _numeric_claim(body: Mapping[str, Any], nom: str, *, required: bool) -> float | None:
    """Réclamation horaire NumericDate : nombre fini, booléens et chaînes refusés."""
    valeur = body.get(nom)
    if valeur is None:
        if required:
            raise TokenError(f"réclamation {nom} obligatoire absente")
        return None
    if isinstance(valeur, bool) or not isinstance(valeur, (int, float)):
        raise TokenError(f"réclamation {nom} non numérique")
    try:
        nombre = float(valeur)
    except OverflowError as exc:
        raise TokenError(f"réclamation {nom} hors bornes") from exc
    if not math.isfinite(nombre):
        raise TokenError(f"réclamation {nom} non numérique")
    return nombre


def groups_to_roles(groups: Sequence[str], mapping: Mapping[str, str]) -> str | None:
    """Déduit le rôle d'un workspace à partir des groupes OIDC.

    ``mapping`` associe un groupe OIDC à un rôle de l'API ; le rôle le plus
    fort rencontré est retenu. Aucun groupe connu ne donne aucun rôle.
    """
    rangs = {"viewer": 0, "editor": 1, "reviewer": 2, "publisher": 3, "owner": 4}
    roles = [rangs[mapping[str(g)]] for g in groups
             if str(g) in mapping and mapping[str(g)] in rangs]
    if not roles:
        return None
    return next(r for r, rang in rangs.items() if rang == max(roles))
