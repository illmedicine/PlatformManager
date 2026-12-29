# Hosting Platform Manager

Platform Manager is one Python process (standard library only) that serves the web pages and a JSON API, and keeps its state in files: a saved copy of the last sync, uploads, the sign-in audit trail and role changes. That shapes every hosting choice below.

## Rules that apply everywhere

1. **One running copy.** State lives in files and a daily sync runs inside the process. Set the maximum instances to 1 and do not scale out.
2. **A persistent folder.** Point `PPM_DATA_DIR` at a volume that survives restarts (Azure Files, a Cloud Storage volume, a mounted disk). Without it the sign-in audit, uploads and role changes are lost on restart. The saved sync snapshot is only written on Windows (it is encrypted with DPAPI); elsewhere the first sync after a restart rebuilds it.
3. **Sign-in must be on for any shared host.** The server refuses to start when it would listen on a public address, accept any client address and have no sign-in. Use **Microsoft Entra** sign-in on every non-Windows host. Windows (integrated) sign-in only works on a domain-joined Windows server.
4. **HTTPS.** Microsoft Entra only accepts `http` for `localhost`. Cloud Run, Container Apps and App Service give you HTTPS; put the address people open in `sso.publicUrl`, and register `<publicUrl>/auth/callback` as a redirect URI on the app registration (the **Connect your tenant** page tells you how, and writes the request for your Entra administrator).
5. **Secrets.** The client secret is read from the environment variable named in `tenant.secretEnv` (default `PPM_CLIENT_SECRET`). Never put it in `config/powerplatform.json`, in git or in a container image. Use Key Vault, Secret Manager or your platform's secret store.
6. **Configuration without a file.** Hosts with no config file can pass the whole configuration in the environment variable `PPM_CONFIG_JSON` (one line of JSON; the Setup page's **Build your configuration** produces it).
7. **Ports and addresses.** `PORT` (or `PPM_PORT`) sets the port, `PPM_HOST` the listen address. The container image already uses `0.0.0.0` and `8080`.

## Order of work for a new organisation

1. Run locally in demo mode and open **Reference & setup > Connect your tenant**.
2. Create the app registration (or send the request to the administrator who can).
3. Build the configuration, set the secret, run locally against your tenant, press **Sync all**.
4. Only then move it to a shared host, with sign-in on.

## Windows server (the primary host)

```
git clone <your repository> C:\Apps\PlatformManager
cd C:\Apps\PlatformManager
setx PPM_CLIENT_SECRET "<secret>"        # or use the encrypted store: python tools\provision_entra_app.py, scripts\Export-PpmSecret.ps1
copy config\powerplatform.example.json config\powerplatform.json   # then edit, or paste what the Setup page built
python tools\server.py
```

To keep it running after logoff and restart: `scripts\Register-AlwaysOnTask.ps1` (asks for the service account password) and `scripts\Open-PpmFirewall.ps1` to open the port to your network only. `scripts\Install-OnServer.ps1` copies a new build over a running copy.

## Linux

```
git clone <your repository> /opt/platform-manager
cd /opt/platform-manager
cp config/powerplatform.example.json config/powerplatform.json   # edit
sudo install -d -m 700 /var/lib/platform-manager
```

`/etc/systemd/system/platform-manager.service`:

```
[Unit]
Description=Platform Manager
After=network-online.target

[Service]
User=ppm
WorkingDirectory=/opt/platform-manager
Environment=PPM_DATA_DIR=/var/lib/platform-manager
EnvironmentFile=/etc/platform-manager.env      # contains PPM_CLIENT_SECRET=...  (chmod 600)
ExecStart=/usr/bin/python3 tools/server.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Put it behind an HTTPS reverse proxy (nginx, Caddy) and set `sso.publicUrl` to the public address. The proxy must forward the original `Host` header.

## Docker

```
docker build -t platform-manager .
docker run -p 8080:8080 -v ppm-data:/data \
  -e PPM_CONFIG_JSON="$(cat config/powerplatform.json | tr -d '\n')" \
  -e PPM_CLIENT_SECRET="<secret>" platform-manager
```

## Azure (Container Apps)

Build and run from source with the Azure CLI (needs `az` and an Azure subscription where you can create resources):

```
az group create -n rg-platform-manager -l eastus
az containerapp up -n platform-manager -g rg-platform-manager --source . --ingress external --target-port 8080
az containerapp update -n platform-manager -g rg-platform-manager --min-replicas 1 --max-replicas 1
az containerapp secret set -n platform-manager -g rg-platform-manager --secrets client-secret=<secret>
az containerapp update -n platform-manager -g rg-platform-manager \
  --set-env-vars PPM_CLIENT_SECRET=secretref:client-secret PPM_DATA_DIR=/data \
                 "PPM_CONFIG_JSON=$(cat config/powerplatform.json | tr -d '\n')"
```

Mount an Azure Files share at `/data` (Container Apps environment storage) so state survives restarts. Prefer a Key Vault reference over a plain secret for the client secret.

**App Service for Containers** works the same way: use the image, set the app settings above, set the always-on option and one instance, and mount an Azure Files path at `/data`.

## Google Cloud Run (with Firebase Hosting in front, optional)

```
gcloud run deploy platform-manager --source . --region us-east1 --allow-unauthenticated \
  --min-instances 1 --max-instances 1 --no-cpu-throttling --port 8080 \
  --set-env-vars "PPM_DATA_DIR=/data,PPM_CONFIG_JSON=$(cat config/powerplatform.json | tr -d '\n')" \
  --set-secrets PPM_CLIENT_SECRET=ppm-client-secret:latest
```

`--allow-unauthenticated` only opens the door to the sign-in page: people still sign in with Microsoft, and the server answers nothing without it. `--no-cpu-throttling` keeps the daily sync running between requests. Mount a Cloud Storage bucket volume at `/data` for state.

To serve it from your Firebase Hosting domain, `firebase.json` is included: it rewrites every path to the Cloud Run service `platform-manager` in `us-east1`. Change the region if you deploy elsewhere, then `firebase deploy --only hosting`. Use that Firebase address as `sso.publicUrl`.

Firebase Hosting by itself (static files only) cannot run Platform Manager: it needs the Python server.

## GitHub

- Push this repository to your own GitHub organisation. `.gitignore` already keeps `config/powerplatform.json`, `data/`, `logs/`, keys and certificates out.
- `.github/workflows/tests.yml` runs the tests on Windows (required) and Linux (reported only).
- Keep the client secret in GitHub **Secrets** if you deploy from Actions, never in the repository.
- Do not commit exports from your tenant (people lists, sign-in logs, spreadsheets): they are personal data.

## Updating

Pull the new version, run the tests from a copy of the repository (not from the folder that holds your live `data/`), copy it over the running copy, restart. Configuration, data and logs are not part of the repository, so they are not overwritten.

## When it does not start

- "Refusing to start: the server would listen on a public address ... no sign-in": turn on `sso` in the configuration (Entra) or narrow `allowedCidrs`.
- Demo data appears although you configured it: the configuration was not found or is not valid JSON. The server log says which.
- Sign-in answers only 503: `sso.enabled` is on but something is missing (redirect address, secret, client ID). The log names it. To recover: set `sso.enabled` to false and restart.
- A data source is red on **Data sources**: the message names the permission or consent that is still missing. The **Connect your tenant** page lists what each source needs.
