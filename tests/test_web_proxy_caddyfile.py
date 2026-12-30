"""Check image hardening, response headers and expanded Caddyfile structure."""

from __future__ import annotations

import re
import unittest

from web_proxy_support import WebProxyTestCase


def _strip_comment(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith("#"):
        return ""
    return stripped


def _extract_site_block(caddyfile: str, site_addr: str = ":8080") -> str:
    lines = caddyfile.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line.strip() == f"{site_addr} {{":
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"site block {site_addr} not found")
    depth = 1
    body: list[str] = []
    for line in lines[start:]:
        code = _strip_comment(line)
        opens = code.count("{")
        closes = code.count("}")
        if depth + opens - closes == 0:
            return "\n".join(body) + "\n"
        depth += opens - closes
        body.append(line)
    raise AssertionError(f"unterminated site block {site_addr}")


def _extract_block(text: str, header_prefix: str) -> str:
    lines = text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if _strip_comment(line) == f"{header_prefix} {{":
            start = idx + 1
            break
    if start is None:
        raise AssertionError(f"block {header_prefix!r} not found")
    depth = 1
    body: list[str] = []
    for line in lines[start:]:
        code = _strip_comment(line)
        opens = code.count("{")
        closes = code.count("}")
        if depth + opens - closes == 0:
            return "\n".join(body) + "\n"
        depth += opens - closes
        body.append(line)
    raise AssertionError(f"unterminated block {header_prefix!r}")


def _parse_site_matchers(site_body: str) -> dict[str, str]:
    """Return site-level named matcher definitions and assert none are nested."""
    matchers: dict[str, str] = {}
    depth = 0
    current_name: str | None = None
    current_lines: list[str] = []

    for line in site_body.splitlines():
        code = _strip_comment(line)
        if not code:
            continue
        if current_name is not None:
            current_lines.append(code)
            depth += code.count("{") - code.count("}")
            if depth == 0:
                matchers[current_name] = "\n".join(current_lines)
                current_name = None
                current_lines = []
            continue

        if code.startswith("@"):
            if depth != 0:
                raise AssertionError(
                    f"Caddy v2 forbids named matcher definition inside nested block: {code}"
                )
            name = code.split()[0]
            if name in matchers:
                raise AssertionError(f"duplicate named matcher {name}")
            if code.endswith("{"):
                current_name = name
                current_lines = [code]
                depth = 1
            else:
                matchers[name] = code
            continue

        depth += code.count("{") - code.count("}")
        if depth < 0:
            raise AssertionError(f"unbalanced closing brace at: {code}")

    if depth != 0 or current_name is not None:
        raise AssertionError("unbalanced braces in site block")
    return matchers


class WebProxyContractTests(WebProxyTestCase):
    def _expand_caddyfile(self, verifier_upstream: str | None) -> str:
        proc, root = self._run_entrypoint(verifier_upstream)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        caddy_dir = root / "caddy"
        matchers_inc = (caddy_dir / "verifier-matchers.caddy").read_text(encoding="utf-8")
        routes_inc = (caddy_dir / "verifier.caddy").read_text(encoding="utf-8")
        expanded = self.caddyfile.replace(
            "\timport /tmp/caddy/verifier-matchers.caddy", matchers_inc.rstrip("\n")
        )
        expanded = expanded.replace(
            "\t\timport /tmp/caddy/verifier.caddy", routes_inc.rstrip("\n")
        )
        return expanded

    def test_dockerfile_hardening_and_pinning_markers(self):
        self.assertIn("ARG NODE_IMAGE=node:22-alpine", self.dockerfile)
        self.assertIn("ARG CADDY_IMAGE=caddy:2-alpine", self.dockerfile)
        self.assertIn("FROM ${NODE_IMAGE} AS build", self.dockerfile)
        self.assertIn("FROM ${CADDY_IMAGE} AS runtime", self.dockerfile)
        self.assertIn("addgroup -g 1000 -S caddy", self.dockerfile)
        self.assertIn("adduser -u 1000 -S -G caddy", self.dockerfile)
        self.assertIn("COPY --from=build --chown=1000:1000 /src/dist /srv", self.dockerfile)
        self.assertIn("XDG_CONFIG_HOME=/tmp/caddy/config", self.dockerfile)
        self.assertIn("XDG_DATA_HOME=/tmp/caddy/data", self.dockerfile)
        self.assertIn("USER 1000:1000", self.dockerfile)
        self.assertIn('ENTRYPOINT ["/usr/local/bin/web-entrypoint.sh"]', self.dockerfile)

        # Baseline security headers (T03 + T08 + T09).
        for directive in (
            'X-Content-Type-Options "nosniff"',
            'X-Frame-Options "DENY"',
            'Referrer-Policy "strict-origin-when-cross-origin"',
            'Permissions-Policy "camera=(), microphone=(), geolocation=()"',
            "Content-Security-Policy \"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://github.com https://avatars.githubusercontent.com; font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'\"",
            "-Server",
            "max_size 16777216",
            "max_size 4194304",
            "max_size 65536",
        ):
            self.assertIn(directive, self.caddyfile)

    def test_caddyfile_structural_invariants_in_both_modes(self):
        for upstream in (None, "verifier:8792"):
            with self.subTest(upstream=upstream):
                expanded = self._expand_caddyfile(upstream)
                site_body = _extract_site_block(expanded, ":8080")
                matchers = _parse_site_matchers(site_body)

                # All matchers used inside the site block must be defined at site level,
                # and every defined matcher must actually be referenced.
                route_body = _extract_block(site_body, "route")
                referenced = set(re.findall(r"(?<!\S)@[A-Za-z0-9_]+", route_body))
                self.assertEqual(referenced, set(matchers.keys()))

                # Inside outer route {}, all handle blocks must be strictly consecutive.
                top_directives: list[str] = []
                depth = 0
                for line in route_body.splitlines():
                    code = _strip_comment(line)
                    if not code:
                        continue
                    if depth == 0:
                        top_directives.append(code.split()[0])
                    depth += code.count("{") - code.count("}")
                self.assertEqual(depth, 0)
                first_handle = top_directives.index("handle")
                self.assertTrue(
                    all(d == "handle" for d in top_directives[first_handle:]),
                    f"non-handle directive interleaved after first handle: {top_directives}",
                )

                # Both @spa and @accountPage wrap rewrite + no-store + file_server in nested route {}.
                for block_name in ("handle @spa", "handle @accountPage"):
                    block = _extract_block(route_body, block_name)
                    inner_route = _extract_block(block, "route")
                    self.assertIn("rewrite * /index.html", inner_route)
                    self.assertIn('header Cache-Control "no-store"', inner_route)
                    self.assertIn("file_server", inner_route)


if __name__ == "__main__":
    unittest.main()
