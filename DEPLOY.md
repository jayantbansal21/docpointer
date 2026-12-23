# Deployment

The live part and its Postgres run on Railway. A static page with the saved samples can run on GitHub Pages, but we do not publish it now.

The image runs the migration, the API and the worker in one container. It needs 1 GB of memory. In a test with large photos, a PDF of 3 pages and hostile files, the peak was 854 MB.

Put the service behind a proxy that closes idle connections. The service has no time limit for a connection that sends nothing.

## 1. Live part

Install the command line tool and sign in.

```bash
brew install railway
```

```bash
railway login
```

Run these commands in this folder. They create the project, the database and an empty service.

```bash
railway init --name docpointer
```

```bash
railway add --database postgres
```

```bash
railway add --service app
```

Set the variables of the service.

```bash
railway variable set --service app 'DATABASE_URL=${{Postgres.DATABASE_URL}}' OCR_THREADS=2 TRUSTED_PROXY_HOPS=2 RAILWAY_DEPLOYMENT_DRAINING_SECONDS=10 ALLOWED_ORIGIN=https://GITHUB_NAME.github.io
```

Enter `OPENAI_API_KEY` in the Railway dashboard: service `app`, tab "Variables". Then open the menu of the variable and select "Seal". Nobody can read a sealed value again.

Railway writes two addresses in `X-Forwarded-For`: the visitor and its own edge server. So `TRUSTED_PROXY_HOPS` is 2. We measured this on 23 December 2026.

Deploy from a git clone. Then the tool does not upload the files that `.gitignore` names. In a folder without git, copy the files of the image to a clean folder first, so that `.env` stays on your computer.

```bash
railway up --service app
```

```bash
railway domain --service app
```

In the service settings, set the health check path to `/ready`.

## 2. Checks after each deployment

1. Open `/health` and `/ready`. Both must answer with `ok`.
2. Run one sample. The result must agree with the saved result.
3. Send 11 runs with a false `X-Forwarded-For` that changes each time. The last run must get `429`. If it does not, `TRUSTED_PROXY_HOPS` is wrong.
4. Send a file of 6 MB. The answer must be `413`, and not a lost connection.
5. Look at the memory use in the dashboard.

## 3. Static page

Make the page with the address of the live part. Publish only the content of `dist/`.

```bash
PYTHONPATH=src .venv/bin/python scripts/build_pages.py https://SERVICE_ADDRESS
```

## Cost

Railway charges $10 for 1 GB of memory each month and $20 for one vCPU each month (December 2026). The trial has a credit of $5 for 30 days. When the credit ends, the services stop. A static page on GitHub Pages does not need them.

## Turn it off

```bash
railway delete
```
