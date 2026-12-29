# Platform Manager

An administration dashboard and build workspace for Microsoft 365, Power Platform, Power BI and Fabric, Dynamics 365, SharePoint and Microsoft Copilot. It reads your tenant (read-only), shows licences, usage, governance, spend and risks in one place, helps you build apps, flows and admin scripts, and can check licence and renewal decisions against live usage.

- Python 3 standard library on the server. No pip packages. Vanilla JavaScript in the browser. No build step.
- Commercial Microsoft 365 cloud only.
- Every collector is read-only. Nothing is written to your tenant by the dashboard.

## Try it in two minutes (demo data, nothing connected)

```
python tools/server.py --demo
```

Open http://127.0.0.1:8780 and look around. Everything on screen is generated sample data.

## Connect your own tenant

1. Start the server with no configuration: `python tools/server.py`. With no `config/powerplatform.json` it serves demo data and says so.
2. Open **Reference & setup > Connect your tenant**. It walks you through, for each data source:
   - what it reads and the exact application permissions it needs;
   - what to do if you are a **Global Administrator**;
   - what you can do yourself and what to ask for if you are a **limited administrator** (admin of only some areas), with a request you can copy into an email or a service ticket;
   - the **sign-in options** for your people (Microsoft Entra, or Windows on a domain-joined Windows host), including the request to send to your Entra administrator;
   - a form that **builds your `config/powerplatform.json`**.
3. Save the configuration as `config/powerplatform.json`, keep the client secret in the environment variable `PPM_CLIENT_SECRET` (never in the file), restart.
4. Open **Data sources** and press **Sync all**. The first full sync can take a while on a large tenant; after that a daily sync runs at the time in `dailySync`.

The same guidance is in [docs/ADMIN-REQUESTS.md](docs/ADMIN-REQUESTS.md): print it, or send it to the person who administers the part you cannot.

No administrator at all? You can still use the **demo**, the **upload** pages (drop in an Excel or CSV export from the Microsoft admin centers) and the **Insights Analyzer**, which need no connection.

## Where to run it

| Where | How |
| --- | --- |
| Your PC or a Windows server | `python tools/server.py` (Windows can also use `scripts/Register-AlwaysOnTask.ps1` to keep it running) |
| Linux | `python3 tools/server.py`, systemd unit in [docs/DEPLOY.md](docs/DEPLOY.md) |
| Docker | `docker build -t platform-manager .` |
| Azure | Container Apps or App Service for Containers: [docs/DEPLOY.md](docs/DEPLOY.md) |
| Google Cloud Run, with Firebase Hosting in front | [docs/DEPLOY.md](docs/DEPLOY.md), `firebase.json` is included |
| GitHub | Fork or import this repository. `.github/workflows/tests.yml` runs the tests. Secrets and tenant data are git-ignored |

Read [docs/DEPLOY.md](docs/DEPLOY.md) before putting it on a shared host: sign-in must be on, and the server keeps its state in files (one running copy, a persistent folder).

## Roles

Three roles, decided by Microsoft sign-in: **User** (their own overview and the builder), **Contracts** (also the renewal and contract tools) and **Admin** (everything). People are placed in a role from the configuration, from Entra app roles or groups, or by an administrator on the **Users & roles** page. Unlisted pages are admin-only.

## Features

- Live inventory and governance for each product: licences, usage, flows, apps, environments, DLP, capacities, sites, Copilot, Dynamics and Power BI activity.
- People: one person's licences and latest activity per product, group lookup and risk review.
- Renewal and licence analysis: waste, decision reconciliation against telemetry, contract review, pricing position, Premium to Fabric planning.
- Azure AI Foundry area: the AI agents, their settings, private knowledge, learning meters, models and an AI spend view.
- AI builders for each product (drafts only; nothing is run), off unless you turn AI on, with a free local model (Ollama) or Azure OpenAI.
- Privacy & security page generated from the running settings, not from a template.

## Safety rules the code follows

- Secrets never go in files. `config/powerplatform.json`, `data/` and `logs/` are git-ignored.
- The server refuses to listen on a public address with no sign-in.
- Role checks are default-deny: a new route is admin-only until it is listed.
- Tenant data saved to disk (`data/snapshot.dat`) is encrypted with Windows DPAPI; on other systems nothing is saved, so keep `PPM_DATA_DIR` on a protected volume.

## Tests

```
python -m unittest discover -s tests
```

Run them from a copy of the repository, not from a folder that holds live data.

## Making it yours

- Name, logo and colours: `assets/img/favicon.svg` and the `:root` variables at the top of `assets/css/app.css`.
- Organisation defaults for the renewal tools (name, home domains, constraints that apply to you): `assets/js/analyze/orgdefaults.js`.
- Your own security standards on the Privacy & security page: `privacy.orgStandards` in the configuration.
- Time zone and time of the daily sync: `dailySync` in the configuration.

More detail on the code layout, the API and the data sources is in [docs/PLATFORM-REFERENCE.md](docs/PLATFORM-REFERENCE.md) and `knowledge/`.
