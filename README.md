# VLSI Job Hunter

Scans 30+ chip companies for VLSI jobs and internships every 30 minutes on GitHub's free servers
and publishes a phone-friendly website with GitHub Pages.

- `scan_once.py` – one scan, then builds the website into `site/`
- `.github/workflows/scan.yml` – runs it every 30 minutes; saved jobs live on the `saved` branch
- `server.py` + `Start JobHunter.bat` – the full version that runs on your own PC

Email alerts (optional): repository **Settings → Secrets and variables → Actions → New repository secret**
- `GMAIL_USER` – your Gmail address
- `GMAIL_APP_PASSWORD` – a Gmail app password (https://myaccount.google.com/apppasswords)
- `ALERT_TO` – where to send alerts (optional, defaults to GMAIL_USER)

Settings (companies, search words, daily summary time) are in `config.json`.
