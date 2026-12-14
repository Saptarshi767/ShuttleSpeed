"""Serve sections of the app on their own subdomains.

Off unless SHUTTLE_BASE_DOMAIN is set (e.g. "shuttlespeed.in"). Then, by default:

    auth.shuttlespeed.in     sign in, email codes, forgot / reset password, sign out
    admin.shuttlespeed.in    payment rules, users and access
    app.shuttlespeed.in      everything else (dashboard, reports, trips, payments, data)

SHUTTLE_SUBDOMAINS changes the split, as "blueprint=subdomain" pairs plus "*=" for the rest,
e.g. "auth=auth,*=app" puts the admin pages on app. too (useful if the host limits how many
custom domains you can add).

A request for a page on the wrong host is redirected to the right one, and links are built
with the right host, so one login (a cookie set on the parent domain) works across all of them.
Any other host (the *.onrender.com address, the bare domain) redirects to the app subdomain,
except /healthz, which answers on every host for the platform's health check.

The parent domain may also serve other sites, so in this mode the cookies get names of their
own: a "session" cookie set on the parent domain by another site would otherwise replace ours.
"""
from __future__ import annotations

import os

from flask import Flask, redirect, request

DEFAULT_SPLIT = "auth=auth,admin=admin,*=app"
# the session-timeout checks are called by the page's own script, so they answer on the page's host
ANY_HOST_ENDPOINTS = {"static", "healthz", "session_status", "session_keep_alive"}
# Cookie names used when the cookies are shared across the parent domain (see module docstring).
SESSION_COOKIE_NAME = "shuttle_accounts"
REMEMBER_COOKIE_NAME = "shuttle_accounts_remember"


def _parse(raw: str) -> dict[str, str]:
    split = {}
    for pair in raw.split(","):
        if "=" in pair:
            blueprint, sub = (p.strip() for p in pair.split("=", 1))
            if blueprint and sub:
                split[blueprint] = sub
    split.setdefault("*", "app")
    return split


class HostMap:
    def __init__(self, base: str, split: dict[str, str]):
        self.base = base.strip().lower().strip(".")
        self.split = split

    @property
    def cookie_domain(self) -> str:
        return self.base.split(":")[0]

    @property
    def hosts(self) -> set[str]:
        return {f"{sub}.{self.base}" for sub in self.split.values()}

    @property
    def default_host(self) -> str:
        return f"{self.split['*']}.{self.base}"

    def host_for(self, endpoint: str | None) -> str | None:
        if not endpoint or endpoint in ANY_HOST_ENDPOINTS:
            return None
        blueprint = endpoint.rsplit(".", 1)[0] if "." in endpoint else ""
        return f"{self.split.get(blueprint, self.split['*'])}.{self.base}"


def from_env() -> HostMap | None:
    base = (os.environ.get("SHUTTLE_BASE_DOMAIN") or "").strip()
    if not base:
        return None
    return HostMap(base, _parse(os.environ.get("SHUTTLE_SUBDOMAINS") or DEFAULT_SPLIT))


def init_app(app: Flask, hostmap: HostMap | None) -> None:
    app.extensions["shuttle_hosts"] = hostmap
    if hostmap is None:
        return
    app.config.update(SESSION_COOKIE_DOMAIN=hostmap.cookie_domain,
                      REMEMBER_COOKIE_DOMAIN=hostmap.cookie_domain,
                      SESSION_COOKIE_NAME=SESSION_COOKIE_NAME,
                      REMEMBER_COOKIE_NAME=REMEMBER_COOKIE_NAME)

    @app.before_request
    def _route_by_host():
        if request.endpoint in ANY_HOST_ENDPOINTS:
            return None
        host = request.host.lower()
        expected = hostmap.host_for(request.endpoint)
        if expected is None:  # unknown path: send strangers to the app, 404 on our own hosts
            if host in hostmap.hosts:
                return None
            expected = hostmap.default_host
        if host == expected:
            return None
        query = request.query_string.decode()
        target = f"{request.scheme}://{expected}{request.path}" + (f"?{query}" if query else "")
        # 307 keeps the method and form body for POSTs; GETs get an ordinary redirect
        return redirect(target, 302 if request.method in ("GET", "HEAD") else 307)


def current(app: Flask) -> HostMap | None:
    return app.extensions.get("shuttle_hosts")
