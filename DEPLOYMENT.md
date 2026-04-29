# Deployment Guide

This bot must be hosted on an always-on server if you want it to keep working while your Mac is closed or offline.

## What To Deploy

- FastAPI webhook server: `line_bot_server.py`
- Playwright browser runtime for OTA scraping
- Secure environment variables for LINE and Beds24

## Recommended Defaults

- Live nightly pricing mode
  - `USE_LIVE_DATES=true`
  - `LIVE_STAY_NIGHTS=1`
- Start with small scrape depth
  - `DEFAULT_MAX_PAGES=2`

## Required Environment Variables

- `LINE_CHANNEL_ACCESS_TOKEN`
- `LINE_CHANNEL_SECRET`
- `LINE_USER_ID`
- `BEDS24_TOKEN`
- `BEDS24_PROPERTY_IDS`

## Optional Environment Variables

- `USE_LIVE_DATES=true`
- `LIVE_STAY_NIGHTS=1`
- `DEFAULT_MAX_PAGES=2`
- `HEADLESS=true`
- `TIMEOUT_MS=45000`
- `BASE_PRICE=12000`
- `OUTPUT_DIR=outputs/market_fusion`
- `BEDS24_BASE_URL=https://beds24.com/api/v2`
- `TOTAL_UNITS=10`
- `EMPTY_UNITS=5`
- `RECENT_BOOKINGS_7D=0`

## Railway

1. Push this project to GitHub.
2. Create a new Railway project from the repo.
3. Add all required environment variables.
4. Railway should detect the `Dockerfile`.
5. Set your LINE webhook URL to:

`https://YOUR-RAILWAY-DOMAIN/webhook`

6. Check health:

`https://YOUR-RAILWAY-DOMAIN/health`

## Render

1. Push this project to GitHub.
2. Create a new Web Service in Render from the repo.
3. Choose Docker deployment.
4. Add all required environment variables.
5. Set health check path to `/health`.
6. Set your LINE webhook URL to:

`https://YOUR-RENDER-DOMAIN/webhook`

You can also start from `render.yaml`.

## Local Docker Test

```bash
docker build -t line-pricing-bot .
docker run --rm -p 8000:8000 \
  -e LINE_CHANNEL_ACCESS_TOKEN='replace-me' \
  -e LINE_CHANNEL_SECRET='replace-me' \
  -e LINE_USER_ID='replace-me' \
  -e BEDS24_TOKEN='replace-me' \
  -e BEDS24_PROPERTY_IDS='184937' \
  line-pricing-bot
```

Then open:

- `http://localhost:8000/health`

## Notes

- If the bot is deployed, you do not need `ngrok`.
- Your Mac can be turned off once the deployed webhook is live.
- Rotate any LINE or Beds24 secrets that were pasted into chat during testing.
