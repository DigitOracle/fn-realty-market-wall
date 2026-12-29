# The refresh job on the Google Cloud machine

Runs on `najma-ask` (project `digitalchemy`, zone `me-central1-c`, Doha), which is shared with the Najma service. It has its own user
(`fnwall`), its own folder (`/opt/fn-wall`) and small memory and processor limits.

At 09:00, 11:00, 13:00, 15:00 and 17:00 Dubai it asks the Dubai Land Department gateway for the newest deals, pushes `public/data/deals.json`
and `pipeline/state/hourly.json` to the branch `hourly`, and that push starts the "Refresh wall" workflow on GitHub, which puts them on
`main` with everything else.

**Cost.** Vercel bills every publish as at least one build minute (USD 0.105 on the Turbo machine, December 2026), and every commit to
`main` is a publish. So this job never pushes to `main`, and Vercel is told not to publish the branch `hourly` (`vercel.json`).

| To | On the machine |
|---|---|
| See the last runs | `sudo journalctl -u fn-wall -n 40` |
| See the next run | `systemctl list-timers fn-wall.timer` |
| Run it now | `sudo systemctl start fn-wall` |
| Pause it / start it again | `sudo systemctl disable --now fn-wall.timer` / `sudo systemctl enable --now fn-wall.timer` |

**Access.** One SSH key, made on the machine and never copied off it. It is a deploy key of this repository only ("fn-wall on the Google
machine"); deleting it in the repository's settings cuts the machine off.

**Backup.** The laptop task `FN_Wall_Hourly` runs at five past the hour. It refreshes the wall only in the 45 minutes after one of the five
checks, and only when that check did not finish.

**Still from the laptop.** The nightly DLD sales load into MotherDuck and the Instagram scan.
