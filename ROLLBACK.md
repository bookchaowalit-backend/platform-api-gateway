# Rollback to the control plane

How a consumer of the gateway's `/api/*` pilot goes back to the solo-empire control plane,
`infra/api/server.ts`. The rehearsal is offline: [`tests/test_rollback.py`](tests/test_rollback.py)
uses loopback servers and a stand-in control plane. No production rollback has been run from this
document.

## Before you start

- **The control plane must be running.** `infra/api/server.ts` is no longer in the solo-empire tree.
  Its last revisions and the archive `bookchaowalit/platform-legacy-api-archive` are listed in
  [the BOO-147 gate](docs/gates/BOO-147-webhook-provider-map.md#where-the-routes-live-today). This
  repository does not start it and records no live URL for it. Without a running instance there is
  nothing to roll back to.
- **Check that the route still exists there.** In the archive the webhook and `/api/ai/*` routes
  return 410.
- **`/v1/<system>/*` consumers do not use this page's switches.** They go back to the service's direct
  registry URL, as `migration.rollback` in [`contract.json`](contract.json) says. If the route is in
  `enforce` in [`assertion-status.json`](assertion-status.json), first set
  `GATEWAY_ASSERTION_MODE=report` on that service, or direct calls get 403.

## Option 1: bypass the gateway (default)

Use this when the gateway is down or wrong, and for every route behind the control plane's own
Bearer guard.

1. In the consumer's configuration, change the base URL from the gateway to the control plane.
   Keep the path: the pilot forwards `/api/<path>` unchanged.
2. Change the consumer's token from the gateway token to one the control plane accepts.
3. Restart the consumer and call one read route.

The consumer no longer gets the gateway's rate limit, path checks or telemetry.

## Option 2: keep the gateway and forward to the control plane

`UPSTREAM_BASE_URL` is one setting for all of `/api/*`, so this moves every pilot consumer at once.
First check every `/api/*` route in use: the control plane must serve each one, without a token. If
any route fails that check, use option 1 for the consumers that need to go back.

The token rule exists because the gateway never forwards
`Authorization`, so a guarded route answers 401 upstream and the consumer sees
502 `upstream unavailable`. The pilot also rejects query strings and allows only `GET` and `POST`.

1. Set `UPSTREAM_BASE_URL` to the control plane's base URL, without `/api`.
2. If `UPSTREAM_ALLOWED_HOSTS` is set, add the control plane's host to it, even a loopback host. If
   it is empty, only `127.0.0.1`, `localhost` and `::1` are allowed, so set it for any other host.
   The gateway refuses to start when the host is not allowed.
3. Keep `BOOK_API_GATEWAY_TOKEN` set. Without it `/api/*` answers 503.
4. Restart the gateway; it reads these settings only at startup. Consumers change nothing.

This does not affect `/v1/*`.

To undo either option, restore the previous values and restart.

## Rehearse

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v -k rollback
```

| Test | What it proves |
|---|---|
| `test_consumer_bypasses_a_stopped_gateway` | Option 1 works with the gateway stopped, with the control plane's own token and a query string |
| `test_upstream_setting_forwards_to_the_control_plane` | After a restart on the same address, Option 2 moves traffic to the control plane and none to the replaced upstream; the consumer's URL and token stay the same |
| `test_forwarding_cannot_reach_token_guarded_control_plane_routes` | Option 2 gives 502 on a guarded route |
| `test_control_plane_host_must_be_allow_listed` | A host missing from `UPSTREAM_ALLOWED_HOSTS` is refused, including loopback when the list is set |

These tests do not compare responses with the real `infra/api/server.ts`; that is the separate
shadow-parity gate.
