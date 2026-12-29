# The hourly job on the Google Cloud machine

Runs on `najma-ask` (project `digitalchemy`, zone `me-central1-c`, Doha), which is shared with the Najma service. It has its own user
(`fnwall`), its own folder (`/opt/fn-wall`) and small memory and processor limits.

Every hour from 09:00 to 21:00 Dubai it asks the Dubai Land Department gateway for the newest deals, pushes `public/data/deals.json`
and `pipeline/state/hourly.json` to `main`, and that push starts the "Refresh wall" workflow on GitHub.

| To | On the machine |
|---|---|
| See the last runs | `sudo journalctl -u fn-wall -n 40` |
| See the next run | `systemctl list-timers fn-wall.timer` |
| Run it now | `sudo systemctl start fn-wall` |
| Pause it / start it again | `sudo systemctl disable --now fn-wall.timer` / `sudo systemctl enable --now fn-wall.timer` |

**Access.** One SSH key, made on the machine and never copied off it. It is a deploy key of this repository only ("fn-wall on the Google
machine"); deleting it in the repository's settings cuts the machine off.

**Backup.** The laptop task `FN_Wall_Hourly` runs at five past the hour and does nothing when a refresh finished in the last 35 minutes.

**Still from the laptop.** The nightly DLD sales load into MotherDuck and the Instagram scan.
