# -*- coding: utf-8 -*-
"""Unit tests for launcher_cert module and certificate verification."""

import json
import os
import sys
import tempfile
import unittest
import subprocess
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "launcher"))

import launcher_cert


class TestLauncherCert(unittest.TestCase):
    def test_ensure_certificates(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            certs_dir = os.path.join(tmp_dir, "certs")
            root_ca = os.path.join(certs_dir, "ca.crt")
            legacy_dir = os.path.join(tmp_dir, "legacy_certs")
            with patch.object(launcher_cert, "CERTS_DIR", certs_dir), \
                 patch.object(launcher_cert, "ROOT_CA", root_ca), \
                 patch.object(launcher_cert, "LEGACY_CERTS_DIR", legacy_dir):
                ok = launcher_cert.ensure_certificates()
                self.assertTrue(ok)
                self.assertTrue(os.path.exists(root_ca))

    def test_ensure_combined_ca_bundle(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            certs_dir = os.path.join(tmp_dir, "certs")
            root_ca = os.path.join(certs_dir, "ca.crt")
            bundle_target = os.path.join(certs_dir, "ca-bundle.crt")
            legacy_dir = os.path.join(tmp_dir, "legacy_certs")
            with patch.object(launcher_cert, "CERTS_DIR", certs_dir), \
                 patch.object(launcher_cert, "ROOT_CA", root_ca), \
                 patch.object(launcher_cert, "COMBINED_CA_BUNDLE", bundle_target), \
                 patch.object(launcher_cert, "LEGACY_CERTS_DIR", legacy_dir):
                bundle_path = launcher_cert.ensure_combined_ca_bundle()
                self.assertTrue(os.path.exists(bundle_path))
                self.assertEqual(bundle_path, bundle_target)
                self.assertGreater(os.path.getsize(bundle_path), 100000)
                with open(bundle_path, "rb") as f:
                    content = f.read()
                self.assertIn(b"Antigravity Local Root CA", content)

    def test_is_root_ca_installed_does_not_crash(self):
        res = launcher_cert.is_root_ca_installed()
        self.assertIsInstance(res, bool)

    def test_leaf_cert_altnames(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            node_script = f"""
            const forge = require('./proxy/node_modules/node-forge');
            const {{ createLeafCertificate }} = require('./proxy/cert_provider');
            const creds = createLeafCertificate({json.dumps(tmp_dir)});
            if (!creds || !creds.cert) process.exit(1);
            const c = forge.pki.certificateFromPem(creds.cert.split('-----END CERTIFICATE-----')[0] + '-----END CERTIFICATE-----');
            const san = c.getExtension('subjectAltName');
            const names = san.altNames.map(a => a.value);
            if (!names.includes('oauth2.googleapis.com')) process.exit(2);
            console.log('Leaf OK');
            process.exit(0);
            """
            repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
            res = subprocess.run(["node", "-e", node_script], cwd=repo_root, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("Leaf OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
