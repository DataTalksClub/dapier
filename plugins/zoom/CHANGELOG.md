# Changelog

## Unreleased

A repeat OAuth consent that lacks a requested scope no longer strands a
connected Zoom account. Zoom accepts only the newest refresh token, and
the callback used to decline the pair just minted and keep the stored one,
which Zoom had already retired: the connection still read connected and
healthy while every refresh failed with `invalid_grant`. When the
connection already holds a refresh token, the callback now verifies and
stores the new pair and records the outcome as `missing_scopes` with
`stored: true`; the connection keeps working with the permissions granted,
and its row and `dapier connections connect` name the missing one. A first
consent that lacks a scope is still refused, and every other provider still
keeps its previous grant. `dapier connections connect` points Zoom at the
Marketplace app's enabled permissions instead of Google's admin-restriction
hint.

A grant the token endpoint rejects at refresh (`invalid_grant`) now marks
the stored token, so the connection reads **Needs reconnect** (health
`expired`) in the console and `dapier connections show|list`, and the daily
expiry digest lists it with its re-auth link. Before, such a connection
kept reading connected and healthy until someone ran a Test or a workflow
failed on it. A transient token-endpoint failure marks nothing, and the
next stored grant (a successful refresh or a consent) replaces the mark.

## 1.0.0 — 2026-10-03

First release as a plugin. No behavior change: the meeting/webinar/
recording/registrant actions, connection-scoped discovery, the health
check, the per-event webhook samples, the trigger chip, and the
`zoom.recordings` poll source registered exactly as before — now from
`plugins/zoom/` (connector package + runners package + a thin plugin.py
entry) with the plugin manifest instead of the hand-maintained core
connector lists.

`connections/zoom.py` (the OAuth connection setup helper) stays in core —
`api/admin/connections.py` imports it directly, and core must not import
plugin code. The `zoom_webhooks` intake Lambda and its API-router wiring
stay core for the same reason.
