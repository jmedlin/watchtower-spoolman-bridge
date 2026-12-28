# Watchtower spools in HelixScreen

This service makes [Watchtower](https://watchtower3d.com) look like a
[Spoolman](https://github.com/Donkie/Spoolman) server, so HelixScreen can show
Watchtower's spools in its own spool screens.

```
HelixScreen -> Moonraker -> this bridge -> Watchtower
```

A HelixScreen plugin cannot do this: plugins are not able to supply spools to
HelixScreen's spool list or filament slots.

## Set up

You need Docker on a machine that can reach Watchtower and that the printer can
reach, and a Watchtower API key with the `read` scope (My Account > API Keys).

1. Copy `.env.example` to `.env` and fill it in.
2. Run `docker compose up -d --build`.
3. Check it with `curl -i http://localhost:7912/api/v1/health`. A failure names
   the reason in the first line.
4. In HelixScreen, open **Settings > Printing > Spoolman**, enter the address of
   the machine running the bridge and port `7912`, and tap **Connect**.
   HelixScreen adds the address to Moonraker's config and restarts Moonraker, so
   do this while nothing is printing.

If the printer already uses a real Spoolman server, this replaces it. A slot that
is linked to a spool number there will show Watchtower's spool with that number,
so link the slots again.

## Set the active spool from Watchtower

Assigning a spool to a printer in Watchtower is not enough for this, because its
API leaves the printer out (see [below](#what-watchtowers-api-is-missing)). Until
that changes, the bridge can go by the spool's location, if you set that to the
printer's name. This is optional, and for printers that hold one spool, not for
multi-spool systems.

Copy `config/printers.example.toml` to `config/printers.toml` and list each
printer with the address of its Moonraker:

```toml
[printers]
Trident = "http://192.0.2.20:7125"
"Voron 0" = "http://192.0.2.21:7125"
```

Restart the bridge after changing the file (`docker compose restart`). Each
printer must use this bridge as its Spoolman server. Then, in Watchtower:

- **To load a spool,** load it on the printer and set its location to the
  printer's name. Case and spacing do not matter. Within about 10 seconds it is
  the active spool in Moonraker and HelixScreen.
- **To unload it,** unload it or change its location. The printer's active spool
  is cleared.

The bridge only acts when Watchtower's assignment changes, so a spool you pick on
the printer stays until then. If two loaded spools have the same printer as their
location, it changes nothing until you fix one. The log says what it did and why.

Moonraker has to trust the machine running the bridge. Its default config trusts
the local network; see `trusted_clients` in `moonraker.conf` if the log says that
Moonraker answered 401.

## What works

- Browsing, searching and filtering spools by location
- Putting a spool in a filament slot, and setting the active spool
- Remaining weight, up to 10 seconds behind Watchtower plus HelixScreen's own
  refresh interval

Spools marked empty or scrapped in Watchtower are treated as archived.

## What does not

- **Changes are refused.** Add, edit and archive spools in Watchtower.
- **Filament use is not reported.** Moonraker sends it, and the bridge drops it.
  Watchtower deducts filament for the prints it tracks, so passing it on would
  count those prints twice. If Watchtower does not track this printer, its spool
  weights will not go down as you print.
- **Watchtower is not told which spool is loaded.** Putting a spool in a slot in
  HelixScreen changes nothing in Watchtower, so load the same spool there too, or
  it may deduct from the wrong one.
- **Temperatures are not sent.** HelixScreen uses its own for the material.
- **NFC tags** stored in Watchtower are not looked up.

The bridge has no password of its own. Anyone who can reach port 7912 can read
the spool list, though not the API key, so keep it on your own network.

## What Watchtower's API is missing

Some of these limits come from Watchtower's public API. As of version 1.10.0:

| Missing from the API | What it means here |
| --- | --- |
| **Which printer, tool or slot a spool is loaded on.** The web app shows it, but the API only gives the status `in_use` and the storage location. The printer's own entry does not name a spool either. | Assigning a spool in Watchtower cannot set the active spool by itself. The location has to name the printer. |
| **A way to load or unload a spool.** | A spool picked in HelixScreen cannot be sent back to Watchtower. |
| **Webhook events for spools.** The events only cover print jobs, printers, alarms, failure detection and shop orders. | The bridge has to keep asking for the spool list, so changes take a few seconds to show up. |
| **Nozzle and bed temperatures.** | HelixScreen falls back to its own values for the material. |

The first one matters most. With the printer and tool in the spool data, the
bridge could follow Watchtower's assignments directly and the location step could
go.

## Develop

```
uv venv --python 3.13 .venv
uv pip install -r requirements-dev.txt
.venv/bin/pytest
```
