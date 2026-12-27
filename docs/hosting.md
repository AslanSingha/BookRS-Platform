# Hosting the demo from this computer

The demo runs on the developer's own PC and is published to the internet
with **Tailscale Funnel**, so anyone with the link can use the Koha OPAC
and its recommendations from a browser, on a computer or a phone, while
the PC is on. Nothing is installed on the visitor's side, and nothing
here costs money: Tailscale's Personal plan is free for non-commercial
use.

Set up once (27 December 2026), it stays: Tailscale and Funnel come back
by themselves after a PC restart, and only the usual start-up in
[`koha-setup.md`](koha-setup.md) is needed.

| Public address | Goes to | What it is |
|---|---|---|
| `https://bookrs.royal-munsell.ts.net` | `127.0.0.1:8080` | Koha's OPAC |
| `https://bookrs.royal-munsell.ts.net:8443` | `127.0.0.1:8000` | the platform's API |

The OPAC page fetches the recommendation script and the public routes
(search by meaning, similar books, genres) from the API in the visitor's
browser, so the API needs its own public address; a browser elsewhere
cannot reach `localhost:8000`. The patron's own lists still go through
Koha, with the session, as before. Everything else stays private: the
staff interface (8081), both databases, and the rest of the machine.

## Setting it up

1. **Tailscale on Windows.** Install it from tailscale.com/download and
   sign in (a GitHub or Google account puts the tailnet on the free
   Personal plan). `tailscale status` in PowerShell lists the PC.

2. **Names.** In the admin console (login.tailscale.com/admin):
   *Machines → ⋯ → Edit machine name* sets the machine's name (here
   `bookrs`, with "auto-generate from OS hostname" off; Windows keeps its
   own name). *DNS → Rename tailnet* chooses the middle part from names
   Tailscale generates (here `royal-munsell`); it cannot be typed freely.
   The address is `<machine>.<tailnet>.ts.net`. Renaming changes the
   links, so settle the names before sharing them.

3. **Funnel**, in PowerShell, once the platform and Koha are running:

   ```powershell
   tailscale funnel --bg 8080
   tailscale funnel --bg --https=8443 8000
   tailscale funnel status
   ```

   The first use prints a link to enable HTTPS and Funnel for the
   tailnet: open it, approve, and run the command again. Funnel allows
   the public ports 443, 8443 and 10000 only. Windows reaches the
   services inside WSL through its forwarded localhost, which
   `curl.exe http://localhost:8000/health` in PowerShell confirms (200).

4. **The API accepts the public OPAC**, in `.env` (in WSL):

   ```bash
   BOOKRS_ALLOWED_ORIGINS=http://localhost:8080,https://bookrs.royal-munsell.ts.net
   ```

   then `docker compose up -d api`: `up` recreates the container, so it
   reads the new value (`restart` would not).
   `docker compose exec -T api printenv BOOKRS_ALLOWED_ORIGINS` shows
   what it has.

5. **The plugin points at the public API.** Staff interface →
   *Administration → Manage plugins → BookRS → Actions → Configure*:
   `api_url` = `https://bookrs.royal-munsell.ts.net:8443`.
   `internal_api_url` stays as it is (Koha's server reaches the platform
   directly). The OPAC pages then fetch from the public address also
   when browsed locally; that works while Funnel is on. If Funnel is
   switched off for good, set `api_url` back to `http://localhost:8000`.

## Checking it

From a phone on **mobile data** (Wi-Fi off, and without the Tailscale
app, so the phone is an outside visitor):

- the OPAC opens over HTTPS, and *Popular in this library* shows books:
  the browser reached the API through the tunnel;
- logging in as the demo patron shows *Recommended for you* and the other
  rows;
- *Search by meaning* answers; rating a book changes *Because you rated*;
- `https://bookrs.royal-munsell.ts.net:8081` does not open (the staff
  interface is not published).

Checked on 27 December 2026: all of the above; the rows stack one card
per line on a phone and read well.

## Switching it off and on

```powershell
tailscale funnel reset                      # off, both addresses
tailscale funnel --bg 8080                  # on again
tailscale funnel --bg --https=8443 8000
```

## What to keep in mind

- **It works while the PC is on** and the system is running: keep the PC
  awake (sleep set to never while plugged in), and avoid restarting it
  before a planned demo. Sleep instead of shutdown also avoids the Koha
  container recreate and its search-index rebuild (see
  [`koha-setup.md`](koha-setup.md)).
- **The daily refit** takes the CPU for some minutes; its time is shown
  by `tools/demo.sh check` (`job refit … next`). Pages stay usable but
  slower then.
- **Anyone with the link can browse.** Change the demo patron's password
  from the one in these docs, and give it only to the people meant to
  log in. Public addresses are found by automated scanners; the staff
  interface stays private, and this is a development Koha
  (koha-testing-docker), not a production install.
- **For a demo available at all times**, the same compose files run on a
  server (for example one at ITC); only `BOOKRS_ALLOWED_ORIGINS` and
  `api_url` change to the server's address.
