"""Identités et jetons OIDC de la Content Factory (PRD-212).

L'API distingue deux natures de sujet :
- l'humain, authentifié par un jeton OIDC (Authentik) ;
- l'agent (orchestrateur, worker), porteur d'un jeton technique.

Un jeton d'agent ne peut jamais se substituer à un jeton humain : c'est ce qui
sépare « l'agent qui propose » de « l'humain qui approuve ».
"""

import base64
import hashlib
import hmac
import json
import time
import unittest

from content_factory.errors import InvalidRequest, PermissionDenied
from content_factory.identity import (AgentPrincipal, HumanPrincipal, JwtVerifier,
                                      OidcToken, StaticTokenDirectory, TokenError)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _jwt(payload: dict, secret: bytes, *, header: dict | None = None) -> str:
    payload = {"iat": int(time.time()), **payload}
    head = {"alg": "HS256", "typ": "JWT"}
    head.update(header or {})
    corps = f"{_b64(json.dumps(head).encode())}.{_b64(json.dumps(payload).encode())}"
    signature = hmac.new(secret, corps.encode(), hashlib.sha256).digest()
    return f"{corps}.{_b64(signature)}"


class TestJwtVerifier(unittest.TestCase):
    def setUp(self):
        self.secret = b"secret-de-test-32-octets-minimum-bien-reel"
        self.verifier = JwtVerifier(issuer="https://auth.example.org/application/o/content-factory/",
                                    audience="content-factory", secret=self.secret,
                                    leeway=5)

    def test_jeton_valide_donne_le_sujet_et_les_roles(self):
        token = _jwt({"sub": "paul@example.org", "email": "paul@example.org",
                      "name": "Paul", "groups": ["content-factory-owners"],
                      "iss": "https://auth.example.org/application/o/content-factory/",
                      "aud": "content-factory", "exp": int(time.time()) + 300}, self.secret)
        claims = self.verifier.verify(token)
        self.assertEqual("paul@example.org", claims.subject)
        self.assertEqual("Paul", claims.display_name)
        self.assertEqual(("content-factory-owners",), claims.groups)

    def test_signature_invalide_refuse_le_jeton(self):
        token = _jwt({"sub": "paul@example.org", "iss": "https://auth.example.org/application/o/content-factory/",
                      "aud": "content-factory", "exp": int(time.time()) + 300}, b"autre-secret-de-32-octets-minimum")
        with self.assertRaises(PermissionDenied):
            self.verifier.verify(token)

    def test_jeton_expire_refuse_le_jeton(self):
        token = _jwt({"sub": "paul@example.org", "iss": "https://auth.example.org/application/o/content-factory/",
                      "aud": "content-factory", "exp": int(time.time()) - 60}, self.secret)
        with self.assertRaises(PermissionDenied):
            self.verifier.verify(token)

    def test_issuer_et_audience_doivent_correspondre(self):
        token = _jwt({"sub": "paul@example.org", "iss": "https://autre.example.org/",
                      "aud": "content-factory", "exp": int(time.time()) + 300}, self.secret)
        with self.assertRaises(PermissionDenied):
            self.verifier.verify(token)
        token = _jwt({"sub": "paul@example.org", "iss": "https://auth.example.org/application/o/content-factory/",
                      "aud": "autre", "exp": int(time.time()) + 300}, self.secret)
        with self.assertRaises(PermissionDenied):
            self.verifier.verify(token)

    def test_alg_none_refuse_le_jeton(self):
        token = _jwt({"sub": "paul@example.org", "iss": "https://auth.example.org/application/o/content-factory/",
                      "aud": "content-factory", "exp": int(time.time()) + 300}, self.secret,
                      header={"alg": "none"})
        with self.assertRaises(PermissionDenied):
            self.verifier.verify(token)

    def test_jeton_mal_forme_refuse_le_jeton(self):
        with self.assertRaises(PermissionDenied):
            self.verifier.verify("pas-un-jwt")

    def _claims(self, **surcharges):
        base = {"sub": "paul@example.org",
                "iss": "https://auth.example.org/application/o/content-factory/",
                "aud": "content-factory", "exp": int(time.time()) + 300}
        base.update(surcharges)
        return {k: v for k, v in base.items() if v is not None}

    def test_exp_et_iat_sont_obligatoires_et_numeriques(self):
        for claims in (self._claims(exp=None), self._claims(exp="demain"),
                       self._claims(exp=True), self._claims(iat="hier"),
                       self._claims(iat=int(time.time()) + 3600),
                       self._claims(nbf="bientot")):
            jeton = _jwt(claims, self.secret)
            with self.subTest(claims=claims), self.assertRaises(TokenError):
                self.verifier.verify(jeton)
        sans_iat = self._claims()
        corps = (f"{_b64(json.dumps({'alg': 'HS256'}).encode())}."
                 f"{_b64(json.dumps(sans_iat).encode())}")
        signature = _b64(hmac.new(self.secret, corps.encode(), hashlib.sha256).digest())
        with self.assertRaises(TokenError):
            self.verifier.verify(f"{corps}.{signature}")

    def test_un_jeton_malforme_donne_token_error_jamais_une_erreur_brute(self):
        entete = _b64(json.dumps({"alg": "HS256"}).encode())
        def signe(charge_b64):
            corps = f"{entete}.{charge_b64}"
            return f"{corps}.{_b64(hmac.new(self.secret, corps.encode(), hashlib.sha256).digest())}"
        cas = [
            f"{entete}.e30.signé-non-ascii-é",          # signature non ASCII
            signe(_b64(b"pas du json")),                # charge illisible
            signe(_b64(b"[1, 2]")),                     # charge non objet
            signe(_b64(json.dumps(self._claims(sub=None) | {"iat": int(time.time())}).encode())),
            "a.b.c", "é.é.é", None, 42,
            f"{_b64(b'[' * 100000)}.e30.sig",           # JSON trop imbriqué (avant signature)
            signe(_b64(b'[' * 100000)),                 # charge trop imbriquée
            signe(_b64(json.dumps(self._claims(exp=10 ** 400) | {"iat": 1}).encode())),
            signe(_b64(json.dumps(self._claims(sub=["x"]) | {"iat": 1}).encode())),
            signe(_b64(json.dumps(self._claims(groups=7) | {"iat": int(time.time())}).encode())),
        ]
        for jeton in cas:
            with self.subTest(jeton=jeton), self.assertRaises(TokenError):
                self.verifier.verify(jeton)


class TestPrincipals(unittest.TestCase):
    def test_un_humain_ne_peut_pas_agir_comme_un_agent(self):
        humain = HumanPrincipal(subject="paul@example.org", display_name="Paul")
        agent = AgentPrincipal(subject="hermes@agent", scopes=("production.create",))
        self.assertNotEqual(humain.kind, agent.kind)
        self.assertFalse(humain.is_agent)
        self.assertTrue(agent.is_agent)

    def test_un_agent_ne_peut_pas_porter_le_role_d_un_humain(self):
        agent = AgentPrincipal(subject="hermes@agent", scopes=("production.create",))
        with self.assertRaises(PermissionDenied):
            agent.as_human()

    def test_un_humain_peut_agir_comme_agent_seulement_avec_un_delegation(self):
        humain = HumanPrincipal(subject="paul@example.org", display_name="Paul")
        with self.assertRaises(PermissionDenied):
            humain.as_agent()


class TestStaticTokenDirectory(unittest.TestCase):
    def setUp(self):
        self.directory = StaticTokenDirectory({
            "jeton-humain-valide": HumanPrincipal(subject="paul@example.org", display_name="Paul"),
            "jeton-agent-valide": AgentPrincipal(subject="hermes@agent", scopes=("production.create",)),
        })

    def test_un_jeton_inconnu_est_refuse(self):
        with self.assertRaises(PermissionDenied):
            self.directory.resolve("jeton-inexistant")

    def test_les_deux_natures_de_jeton_sont_reconnues(self):
        principal = self.directory.resolve("jeton-humain-valide")
        self.assertEqual("paul@example.org", principal.subject)
        self.assertFalse(principal.is_agent)
        agent = self.directory.resolve("jeton-agent-valide")
        self.assertTrue(agent.is_agent)

    def test_un_jeton_vide_est_refuse(self):
        with self.assertRaises(PermissionDenied):
            self.directory.resolve("")


class TestOidcToken(unittest.TestCase):
    def test_un_jeton_sans_subject_est_invalide(self):
        with self.assertRaises(InvalidRequest):
            OidcToken.from_claims({"email": "paul@example.org"})

    def test_les_groupes_sont_normalises_en_tuple_unique(self):
        token = OidcToken.from_claims({"sub": "paul@example.org", "groups": ["a", "a", "b"]})
        self.assertEqual(("a", "b"), token.groups)


if __name__ == "__main__":
    unittest.main()
