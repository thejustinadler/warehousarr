# Warehousarr

**Find the Plex files you’d have the hardest time replacing.** Warehousarr inventories a media library and checks Sonarr and Radarr for evidence that the same movie or episode can be found again. It helps you decide what to back up first when storage is limited.

![Warehousarr library dashboard with fictional demo data](dashboard.png)

## What this preview does

- Refreshes Plex movie and episode metadata daily and retains the last usable inventory if a refresh fails.
- Matches stable movie and series identifiers and exact episodes. A reachable tracker with a seeded match can establish a replacement signal even if another tracker is down.
- Distinguishes **Replacement found**, **Backup candidate**, and **Needs a check**. A candidate needs two qualifying observations at least 24 hours apart; an empty result, ambiguous mapping, or tracker failure is not proof of unavailability.
- Estimates the size of candidate files and keeps private recovery snapshots of the catalogue.

This is a **report-only preview**. It does not copy media, queue downloads, modify Sonarr/Radarr entries, or delete files. A seeded result is not a playback guarantee. The public build does not include the unvalidated copy/deletion workflow.

## Try it with fictional data

Requires Python 3.11+ on Linux or macOS. From this repository:

```sh
python3 warehouse.py --demo --data "$(mktemp -d)"
```

Open [localhost:8766](http://127.0.0.1:8766). No account or media server is needed; demo mode makes no requests to provider APIs.

![Backup candidates filter with fictional demo data](backup-candidates.png)

## Run locally with Docker Compose

1. Create a local `.env` with the base URLs for your own Plex server and, optionally, Sonarr and Radarr. Use local DNS names or IP addresses and the correct ports. Never include passwords or tokens in URLs. The examples below are placeholders:

   ```dotenv
   PLEX_URL=http://plex.example.invalid:32400
   SONARR_URL=http://sonarr.example.invalid:8989
   RADARR_URL=http://radarr.example.invalid:7878
   ```

2. Create a private `secrets/` directory. Add files named `plex_token`, `ui_password`, and, for each configured Arr service, `sonarr_token` or `radarr_token`. Put only the respective token or password in each file. Set host permissions or ACLs so only the operator and container UID 65532 can read them. Do not paste secrets into Compose, commit them, or grant broad filesystem access.
3. Run `docker compose up -d --build`. Browse to `http://127.0.0.1:8766` on the Docker host and sign in as `warehouse` with the password you chose. On a headless NAS, use a private SSH tunnel or a trusted HTTPS reverse proxy rather than exposing the app to the internet. For example, `ssh -L 8766:127.0.0.1:8766 operator@nas.example.invalid` after setting up authorized SSH access.
4. Check startup with `docker compose logs warehousarr`. The worker schedules at most one interactive search per five-minute cycle and defaults to 36 searches per UTC day; large libraries fill in gradually.

## Privacy and operations

The container only needs outbound access to the explicitly configured services. It uses GET requests for inventory and availability checks, mounts no Plex media paths, and keeps catalogue state and recovery snapshots in a dedicated Docker volume. A catalogue can reveal your library contents; treat the volume and your own screenshots as private. Arr API keys typically permit more than reading, even though the app only uses GET; keep them private and rotate exposed credentials. The GitHub screenshots use fictional fixtures, not a live library.

Stop the app with `docker compose down`. Do not remove the data volume unless you intend to discard local reports and snapshots. Test locally with `python3 -m unittest -v`.
