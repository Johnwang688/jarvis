"""Acceptance checks for HUD rework F1: wasm allowed in the v3 window only.

Written by the lead before the build (plan D9). The implementer may not edit this file.
"""

import unittest

from jarvis.v3 import hud, phone


def directives(csp):
    rows = {}
    for part in csp.split(";"):
        words = part.split()
        if words:
            rows[words[0]] = words[1:]
    return rows


class OrbCsp(unittest.TestCase):
    def test_window_allows_wasm_compile_from_self_only(self):
        script = directives(hud.CSP)["script-src"]
        self.assertEqual(script, ["'self'", "'wasm-unsafe-eval'"])

    def test_window_keeps_every_other_directive(self):
        rows = directives(hud.CSP)
        for name, value in {
            "default-src": ["'none'"], "frame-ancestors": ["'none'"], "connect-src": ["'self'"],
            "object-src": ["'none'"], "base-uri": ["'none'"], "form-action": ["'none'"],
        }.items():
            self.assertEqual(rows[name], value, name)
        self.assertNotIn("'unsafe-eval'", hud.CSP)

    def test_phone_policy_unchanged(self):
        self.assertNotIn("wasm-unsafe-eval", phone.CSP)
        self.assertNotIn("unsafe-eval", phone.CSP)


if __name__ == "__main__":
    unittest.main()
